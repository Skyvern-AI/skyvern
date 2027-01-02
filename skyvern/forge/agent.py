import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import os
import random
import re
import secrets
import string
import sys
import time
import uuid
from asyncio.exceptions import CancelledError
from collections.abc import Collection, Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Concatenate, Literal, NamedTuple, ParamSpec, Sequence, Tuple, cast
from urllib.parse import urlparse

import pyotp
import structlog
from openai.types.responses.response import Response as OpenAIResponse
from opentelemetry import trace as otel_trace
from playwright._impl._errors import TargetClosedError
from playwright.async_api import BrowserContext, Page

from skyvern import analytics
from skyvern.config import settings
from skyvern.constants import (
    BROWSER_DOWNLOAD_NO_SIGNAL_GRACE_TIME,
    BROWSER_DOWNLOAD_TIMEOUT,
    BROWSER_DOWNLOADING_SUFFIX,
    BROWSER_PAGE_CLOSE_TIMEOUT,
    DEFAULT_MAX_SCREENSHOT_SCROLLS,
    DEFAULT_MAX_STEPS_PER_RUN_FOR_ORGANIZATION,
    DEFAULT_MAX_TOKENS,
    ERROR_CODE_REASONING_MAX_LENGTH,
    GET_DOWNLOADED_FILES_TIMEOUT,
    SAVE_DOWNLOADED_FILES_TIMEOUT,
    SCRAPE_TYPE_ORDER,
    SPECIAL_FIELD_VERIFICATION_CODE,
    SPECULATIVE_COST_PERSIST_DRAIN_TIMEOUT,
    ScrapeType,
)
from skyvern.errors.errors import (
    BROWSER_DOWNLOAD_FAILED_CODE,
    TARGET_SITE_ERROR_NEXT_STEP,
    TARGET_SITE_ERROR_TITLE,
    GetTOTPVerificationCodeError,
    MailboxNeedsReconnectError,
    MissingTOTPSourceError,
    OTPOutcomeUnconfirmedError,
    ReachMaxRetriesError,
    ReachMaxStepsError,
    SkyvernDefinedError,
    TargetSiteError,
    TimeoutGetTOTPVerificationCodeError,
    UserDefinedError,
    drop_requested_download_failure_reasons,
    filter_to_user_defined_codes,
    rejected_download_reason,
    resolve_error_code_mapping_key,
)
from skyvern.exceptions import (
    BROWSER_CONNECTION_LOST_ERROR_CODE,
    RUN_FINALIZED_ELSEWHERE_REASON,
    BrowserSessionAlreadyOccupiedError,
    BrowserSessionClosed,
    BrowserSessionDegraded,
    BrowserSessionNotFound,
    BrowserSessionOwnershipConflict,
    ChildStartRefusedAfterLeaseLoss,
    CompletionGateTerminationError,
    DownloadCopyError,
    DownloadFileMaxWaitingTime,
    DownloadSaveIncompleteError,
    EmptyScrapePage,
    ExternalBrowserUnavailable,
    FailedToGetTOTPVerificationCode,
    FailedToNavigateToUrl,
    FailedToParseActionInstruction,
    FailedToReloadPage,
    FailedToSendWebhook,
    FailedToTakeScreenshot,
    InvalidTaskStatusTransition,
    InvalidWorkflowTaskURLState,
    MailboxNeedsReconnect,
    MissingBrowserStatePage,
    MissingExtractActionsResponse,
    MultiFieldTotpGroupGone,
    NavigationStartedDownload,
    NoTOTPVerificationCodeFound,
    PDFEmbedBase64DecodeError,
    ScrapingFailed,
    ScrapingFailedBlankPage,
    ScreenshotTargetClosed,
    SessionDownloadRefused,
    SessionDownloadUnfinished,
    SkyvernException,
    SkyvernPageAnalysisTimeout,
    StartUrlDownloadFailed,
    StepTerminationError,
    StepUnableToExecuteError,
    TaskAlreadyCanceled,
    TaskAlreadyTimeout,
    TaskNotFound,
    UnknownErrorWhileCreatingBrowserContext,
    UnsupportedActionType,
    UnsupportedTaskType,
    get_user_facing_exception_message,
    lost_mailbox_provider,
)
from skyvern.experimentation.wait_utils import get_or_create_wait_config, get_wait_time
from skyvern.forge import app
from skyvern.forge.antibot_evidence import prompt_evidence_str
from skyvern.forge.async_operations import AgentPhase, AsyncOperationPool
from skyvern.forge.computer_use_agent import execute_computer_use_agent, redact_for_run
from skyvern.forge.failure_classifier import (
    DOWNLOAD_CUT_SHORT_REASON_CODE,
    V3_BROWSER_CONNECTION_LOST_REASON_CODE,
    V3_EXTRACTION_MISSING_REASON_CODE,
    V3_MODEL_VERDICT_REASON_CODE,
    V3_STOP_CATEGORIES,
    FailureCategory,
    bounded_failure_categories,
    is_captcha_solve_failure,
)
from skyvern.forge.final_failure_diagnostic import annotate_failed_task
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.aws import get_aws_client
from skyvern.forge.sdk.api.files import (
    calculate_sha256_for_file,
    check_downloading_files_and_wait_for_download_to_complete,
    get_path_for_workflow_download_directory,
    list_downloading_files_in_directory,
    list_files_in_directory,
    normalize_download_identity,
    parse_uri_to_path,
    rename_file,
    resolve_run_download_id,
    wait_for_download_finished,
    wait_for_pending_renames,
)
from skyvern.forge.sdk.api.llm.api_handler_factory import (
    LLMAPIHandlerFactory,
    LLMCaller,
    LLMCallerManager,
    get_org_aware_primary_llm_api_handler,
    get_org_aware_secondary_llm_api_handler,
)
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.custom_llm_registry import is_custom_llm_key
from skyvern.forge.sdk.api.llm.exceptions import (
    LLM_PROVIDER_ERROR_RETRYABLE_TASK_TYPE,
    LLM_PROVIDER_ERROR_TYPE,
    LLMResponseMissingActionsError,
    USOnlyModelRequiredError,
)
from skyvern.forge.sdk.api.llm.schema_validator import (
    expected_extraction_root,
    extraction_shape_matches,
    json_type_name,
    validate_and_fill_extraction_result,
)
from skyvern.forge.sdk.api.llm.ui_tars_llm_caller import UITarsLLMCaller
from skyvern.forge.sdk.api.llm.us_only import run_us_only_llm_key
from skyvern.forge.sdk.api.llm.utils import (
    llm_response_log_metadata,
    takes_openai_cache_marks,
    uses_only_anthropic_models,
)
from skyvern.forge.sdk.api.llm.vertex_cache_manager import get_cache_manager
from skyvern.forge.sdk.api.real_gcp import get_gcs_client
from skyvern.forge.sdk.artifact.download_save_budget import download_save_timeout
from skyvern.forge.sdk.artifact.manager import BulkArtifactCreationRequest
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.base import (
    get_download_retry_started_at,
    is_download_timestamp_current,
    scope_session_downloads,
)
from skyvern.forge.sdk.artifact.storage.unique_pdfs import ResponseComparison
from skyvern.forge.sdk.artifact.utils import (
    CELL_DOWNLOAD_COPIES,
    browser_cell_download_artifact_id,
    is_browser_cell_download_uri,
    is_cell_download_copy,
    publish_cell_download_copy,
    verified_cell_download,
)
from skyvern.forge.sdk.browser_action_preflight import (
    observed_page,
    preflight_action,
    preflight_batch,
    stamp_parsed_actions,
)
from skyvern.forge.sdk.cache import extraction_cache
from skyvern.forge.sdk.core import aiohttp_helper, skyvern_context
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.core.security import generate_skyvern_webhook_signature
from skyvern.forge.sdk.core.skyvern_context import (
    ExternalOTPUse,
    MultiFieldTotpAttempt,
    MultiFieldTotpRejection,
    PageReloadRequest,
    RunArm,
    SkyvernContext,
    TypedCodeInParts,
    UnconsumedOTPCode,
    _file_identity,
    action_for_multi_field_totp_persistence,
    canonical_url,
    normalize_multi_field_totp_code,
    redact_multi_field_totp_element_data,
)
from skyvern.forge.sdk.db import unstored_run_texts
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import TaskType
from skyvern.forge.sdk.db.exceptions import NotFoundError
from skyvern.forge.sdk.executor.run_liveness import (
    note_run_finalized,
    run_lease_final_write_blocked,
    run_lease_lost,
    run_write_authority,
)
from skyvern.forge.sdk.experimentation.enrich_tree import resolve_enrich_tree_for_context
from skyvern.forge.sdk.experimentation.llm_prompt_config import resolve_check_user_goal_handler
from skyvern.forge.sdk.experimentation.slim_llm_output import get_slim_output_template_value
from skyvern.forge.sdk.experimentation.task_v1_gpt6_migration import task_v1_gpt6_migration_enabled
from skyvern.forge.sdk.experimentation.transient_ui_capture import (
    decide_transient_ui_suppression,
    emit_transient_ui_popup_telemetry,
    resolve_transient_ui_capture_arm,
    transient_ui_capture_arm,
)
from skyvern.forge.sdk.fail_fast.shadow import record_fail_fast_shadow
from skyvern.forge.sdk.forge_log import exception_log_fields
from skyvern.forge.sdk.log_artifacts import save_step_logs, save_task_logs
from skyvern.forge.sdk.models import TASK_V3_TURN_STEP_CREATED_BY, SpeculativeLLMMetadata, Step, StepStatus
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.har_evidence import HarEvidence, HarEvidenceAvailability
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    external_browser_failure_reason,
    unusable_browser_session_error,
)
from skyvern.forge.sdk.schemas.tasks import Task, TaskRequest, TaskResponse, TaskStatus
from skyvern.forge.sdk.schemas.totp_codes import OTPType
from skyvern.forge.sdk.services.browser_session_artifacts import (
    REDACTED_ARTIFACT,
    TASK_V1_METADATA,
    browser_session_artifact_access,
    browser_session_artifact_system_read,
    child_run_artifact_access,
    redact_descendant_entity,
)
from skyvern.forge.sdk.services.credentials import live_totp_codes, parse_totp_config
from skyvern.forge.sdk.services.request_principal import RequestPrincipal, get_request_principal, task_requester_id
from skyvern.forge.sdk.services.request_reads import (
    ArtifactLink,
    RunStatusLinks,
    artifact_link_digest,
    defer_file_link_issuance,
    note_returned_file_links,
    note_run_status_links,
    request_reads,
    run_status_link_capture,
)
from skyvern.forge.sdk.submission import shadow as submission_shadow
from skyvern.forge.sdk.trace import VerificationTrigger, apply_context_attrs, traced, traced_span
from skyvern.forge.sdk.workflow.block_goal_wrapping import unwrap_goal_fields
from skyvern.forge.sdk.workflow.context_manager import (
    NON_SECRET_CREDENTIAL_FIELDS,
    SECRET_SUBSTRING_MIN_LENGTH,
    WorkflowRunContext,
    secret_input_placeholders,
)
from skyvern.forge.sdk.workflow.models.block import (
    ActionBlock,
    BaseTaskBlock,
    CodeBlock,
    ComputerUseBlock,
    FileDownloadBlock,
    ValidationBlock,
    _is_goto_only,
    _runs_task_v3,
)
from skyvern.forge.sdk.workflow.models.credential_release import ArmedSecret, CredentialReleaseGuard
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameter, WorkflowParameterType
from skyvern.forge.sdk.workflow.models.validators import normalize_blank_totp_identifier
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowRun, WorkflowRunStatus
from skyvern.forge.sdk.workflow.page_derived_templates import (
    NO_RENDER_RECORD,
    UNVERIFIED_ROOT_CLASSES,
    PageDerivedRender,
    owner_render,
)
from skyvern.forge.taskv3 import input_dispatch
from skyvern.forge.taskv3.action_places import ActionPlaces, FilledField, take_picture_of_fields
from skyvern.forge.taskv3.blank_tab import PAGE_PAINTED_JS, blank_tab_fact, stop_stalled_load, tab_shows_nothing
from skyvern.forge.taskv3.earlier_blocks import read_block_record, true_condition_of
from skyvern.forge.taskv3.goal_check import (
    BLOCK_COMPLETION_CHECK_PROMPT_NAME,
    GOAL_CHECK_PROMPT_NAME,
    GoalJudge,
)
from skyvern.forge.taskv3.goal_composition import BlockRecord, CodeProgressRecord, StartingPage, StartUrlDownload
from skyvern.forge.taskv3.loop import (
    ACTION_BLOCK_TARGET_ACTION_RESERVE,
    COMPLETION_GATE_GUARD,
    DEFAULT_MAX_SETTLE_DEFERRALS,
    TELL_PAGE_TOOL_NAME,
    DownloadSettle,
    DownloadUntil,
    DownloadWait,
    LoopOutcome,
    RoundAction,
    TurnRecord,
    UnsavedDownloads,
    UntoldDownloads,
    dialogs_across_contexts,
    submissions_across_contexts,
)
from skyvern.forge.taskv3.new_account_password import with_new_account_password, with_password_record
from skyvern.forge.taskv3.pre_submit_capture import (
    PreSubmitCaptureRing,
    UrlDisplay,
    is_run_sampled,
    pre_submit_screenshot,
)
from skyvern.forge.taskv3.provider_downloads import (
    PROVIDER_BASELINE_TIMEOUT_SECONDS,
    PROVIDER_DOWNLOAD_WAIT_SECONDS,
    ProviderDownloadRecovery,
)
from skyvern.forge.taskv3.recovery_capture_tools import RecoveryCapturePublisher, build_recovery_capture_tools
from skyvern.forge.taskv3.run_arms import (
    ANSWER_AUDIT_LOG_ONLY_FLAG,
    APPLICATION_CONTEXT_FLAG,
    CAPTCHA_LIMITS_OFF_FLAG,
    CHOICE_GROUP_READBACK_FLAG,
    DATE_SEGMENT_AIM_FLAG,
    GPT6_MIGRATION_FLAG,
    INVISIBLE_CAPTCHA_ABSENT_FLAG,
    LLM_ROUTE_FLAG,
    LOGIN_PACE_FLAG,
    TURN_DOM_FLAG,
    UPLOAD_READBACK_FLAG,
    resolve_run_arm,
    run_arm_enabled,
)
from skyvern.forge.taskv3.skills import task_v3_skills
from skyvern.forge.taskv3.target_label import TARGET_VERBS, compose_target_intention, target_facts
from skyvern.forge.taskv3.turn_dom import TurnDomCapture
from skyvern.forge.validation_evidence_router import (
    ValidationRouterMode,
    ValidationRouterResult,
    route_validation_evidence,
)
from skyvern.schemas.runs import CUA_ENGINES, ProxyLocation, RunEngine
from skyvern.schemas.steps import AgentStepOutput
from skyvern.schemas.workflows import BlockType
from skyvern.services import run_service, service_utils, uploaded_file_service
from skyvern.services.action_service import get_action_history
from skyvern.services.error_detection_service import detect_user_defined_errors_for_task
from skyvern.services.otp_service import (
    OTPValue,
    app_asks_person,
    describe_sources_checked,
    describe_webhook_contract_failure,
    extract_totp_from_navigation_inputs,
    is_usable_credential_totp_placeholder,
    iter_totp_from_navigation_inputs,
    poll_otp_value,
    resolve_otp_value,
)
from skyvern.services.run_cancellation import read_run_cancellation
from skyvern.services.webhook_delivery import (
    WEBHOOK_DELIVERY_MAX_ATTEMPTS,
    deliver_webhook_with_retries,
    describe_delivery_error,
    format_http_log_reason,
    status_code_from_exception,
    stored_http_failure_reason,
    stored_no_response_failure_reason,
)
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.image_resizer import Resolution
from skyvern.utils.prompt_engine import (
    MaxStepsReasonResponse,
    enforce_prompt_ceiling_tracked,
    load_prompt_with_elements,
)
from skyvern.utils.prompt_truncation import truncate_extraction_schema, truncate_page_html_for_summary
from skyvern.utils.secret_redaction import (
    clears_numeric_secret_floor,
    collect_redactable_secret_values,
    redact_console_log_bytes,
    redact_har_bytes,
    redact_secrets_from_text,
)
from skyvern.utils.stall_watch import (
    TaskWaitExpired,
    abandon_task,
    cancel_and_wait,
    log_if_stalled,
    wait_for_task,
)
from skyvern.utils.strings import UNTRUSTED_WEB_PAGE_DATA_BEGIN
from skyvern.utils.token_counter import count_tokens
from skyvern.utils.url_validators import strip_query_params
from skyvern.webeye.action_deadline import cancellation_pending
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import (
    TASK_V3_ACTION_DESCRIPTION_PREFIX,
    UNREAD_FIELD_TYPE,
    Action,
    ActionStatus,
    ActionTarget,
    ClickAction,
    ClosePageAction,
    CompleteAction,
    CompleteVerifyResult,
    DecisiveAction,
    DownloadFileAction,
    DragAction,
    ExecuteJsAction,
    ExtractAction,
    GotoUrlAction,
    HoverAction,
    InputTextAction,
    KeypressAction,
    NullAction,
    ReloadPageAction,
    SelectOption,
    SelectOptionAction,
    TerminateAction,
    UploadFileAction,
    VerificationStatus,
    WebAction,
)
from skyvern.webeye.actions.handler import (
    ActionHandler,
    _fill_multi_field_totp_group,
    _refresh_stale_web_action_before_dispatch,
    _register_runtime_otp_value_best_effort,
    _resolve_multi_field_totp_code,
    otp_dispatch_effect,
    otp_single_dispatch,
)
from skyvern.webeye.actions.handler_utils import should_stop_batch_after_dropdown_select
from skyvern.webeye.actions.models import DetailedAgentStepOutput
from skyvern.webeye.actions.multi_field_totp import (
    SECOND_REJECTION_REASON,
    MultiFieldTotpBindingFailure,
    MultiFieldTotpLogContext,
    MultiFieldTotpSubmitControlNotActionable,
    RetryOutcome,
    _multi_field_totp_box_group,
    _refresh_multi_field_totp_group_binding,
    clear_multi_field_totp_boxes,
    code_part_sizes,
    multi_field_totp_candidate_input_count,
    multi_field_totp_group_identity,
    one_time_code_dispatch_kind,
    parse_multi_field_totp_rejection,
    submit_multi_field_totp_retry,
)
from skyvern.webeye.actions.parse_actions import (
    mailbox_reconnect_action,
    parse_actions,
    parse_anthropic_actions,
    parse_cua_actions,
    parse_ui_tars_actions,
)
from skyvern.webeye.actions.responses import STALE_TARGET_TOOL_RESULT, ActionFailure, ActionResult, ActionSuccess
from skyvern.webeye.browser_artifacts import DownloadBinding
from skyvern.webeye.browser_diagnostics import collect_degraded_browser_diagnostics
from skyvern.webeye.browser_driver_errors import is_driver_error
from skyvern.webeye.browser_engine import BrowserEngineSelection, is_any_engine_error
from skyvern.webeye.browser_errors import (
    BrowserTargetClosedError,
    is_content_navigating_message,
    is_context_lost_message,
    is_target_closed_message,
)
from skyvern.webeye.browser_state import (
    BrowserState,
    browser_connection_lost_reason,
    get_browser_connection_loss,
    get_browser_state_diagnostic,
)
from skyvern.webeye.cdp_download_interceptor import (
    DOWNLOAD_CAPTURE_UNAVAILABLE_REASON,
    DownloadTally,
    PayloadRejection,
    _payload_contradiction_reason,
    _sniff_payload_type,
    begin_replay_candidate_hold,
    claimed_type_rejection,
    consume_unsolicited_download_error_for_context,
    download_capture_unavailable,
    download_filename_from_suffix,
    download_limits,
    download_tally_for_context,
    has_download_interceptor_for_context,
    real_download_extension,
    record_download_artifact_outcome_for_context,
    replay_candidate_holds,
    settle_browser_downloads_for_context,
    unique_download_filename,
    unsaved_downloads_since,
)
from skyvern.webeye.computer_surface import (
    BrowserComputerSurface,
    ComputerSurface,
    ComputerSurfaceError,
    SurfaceBrowserState,
)
from skyvern.webeye.dialog_handler import dialog_history
from skyvern.webeye.dom_inspection import read_current_url
from skyvern.webeye.native_downloads import NativeDownloadAttempt, NativeDownloads, download_identities, new_downloads
from skyvern.webeye.navigation import StartUrlSiteError, record_task_nav_error_code
from skyvern.webeye.real_browser_state import RealBrowserState, is_external_browser_state
from skyvern.webeye.scraper.scraped_page import ElementTreeFormat, ScrapedPage, json_to_html
from skyvern.webeye.scraper.scraper import (
    page_is_dead_blank,
    page_is_http_survivor,
    redact_input_values_in_element_trees,
)
from skyvern.webeye.session_downloads import SessionDownload, SessionDownloadWatch, deciding_downloads
from skyvern.webeye.typed_logins import begin_block
from skyvern.webeye.utils.document import get_main_document_loader_id
from skyvern.webeye.utils.page import (
    OTP_INPUT_PRIVACY_JS,
    ScreenshotMode,
    SkyvernFrame,
    build_open_tabs_context,
    screenshot_failure_outcome,
)

LOG = structlog.get_logger()
BLANK_WORKFLOW_TASK_URLS = {"about:blank", ":"}
RECOVERABLE_BLANK_WORKFLOW_TASK_URLS = {":"}
# Consecutive dead-blank recovery attempts allowed per task before falling through to terminal
# failure. Incremented at injection (so a guard-declined close still consumes the cap) and reset on
# any successful step-body scrape.
EMPTY_PAGE_RECOVERY_MAX_ATTEMPTS = 3

# Poll cadence for the read-only claimed-dead-blank settlement observation (mirrors the 1s cadence of
# the download-finished waiter). The observation is bounded by the reservation's remaining grace.
_CLAIMED_DOWNLOAD_GRACE_POLL_SECONDS = 1.0
_IN_FLIGHT_DOWNLOAD_CANCEL_POLL_SECONDS = 1.0
_V3_BLANK_PAGE_SETTLE_POLLS = 8
_V3_BLANK_PAGE_SETTLE_POLL_SECONDS = 0.25

# Healthy steps finish well inside 20 minutes, so a step still running after that is logged with where it is
# waiting, then again every 30 minutes.
STEP_STALL_LOG_FIRST_AFTER_SECONDS = 20 * 60
STEP_STALL_LOG_REPEAT_EVERY_SECONDS = 30 * 60

# Shared by the goal verification and the speculative next-step plan that start together after a step. Each is
# a scrape plus one LLM call, and fewer than 1 in 100,000 of those LLM calls alone runs past 15 minutes.
PARALLEL_VERIFICATION_TIMEOUT_SECONDS = 15 * 60

# How long a polled verification code may be carried to a later plan. Emailed codes outlive this by
# minutes, but a code the page never accepted is better re-polled than submitted indefinitely, and
# two steps' worth is enough to cover a code field that renders one step after the gate fires.
UNCONSUMED_OTP_CODE_TTL_SECONDS = 120.0

_DOWNLOAD_FAILURE_SENTENCES = {
    "file_size_limit": "the file is larger than the {limit:,} byte limit",
    "run_size_limit": "the run's downloads would exceed the {limit:,} byte limit",
    "file_count_limit": "the run already saved its limit of {limit} files",
}


def _session_download_failure(step: Step) -> str | None:
    """Why another attempt at the step's download is not worth it: it passes the same limit, or is still arriving."""
    errors = {SessionDownloadRefused.__name__, SessionDownloadUnfinished.__name__}
    for _, results in (step.output.actions_and_results if step.output else None) or []:
        if results and results[-1].exception_type in errors:
            return results[-1].exception_message
    return None


def _describe_download_failure(reason: str) -> str:
    sentence = _DOWNLOAD_FAILURE_SENTENCES.get(reason)
    limit = download_limits().get(reason)
    return sentence.format(limit=limit) if sentence and limit is not None else "the browser could not save it"


EXTRACT_ACTION_TEMPLATE = "extract-action"
DECISIVE_CRITERION_VALIDATE_TEMPLATE = "decisive-criterion-validate"

CUA_EXECUTE_ACTIONS_DIRECTIVE = (
    "Now perform the required interaction yourself using computer actions on the current screenshot, "
    "working toward the goal. Do not merely describe the steps or ask the human to perform them. "
    "If the current screenshot does not give you enough information to act, or the required action is "
    "not supported, ask one specific clarifying question instead of guessing."
)


def _get_browser_state_for_cleanup(task: Task) -> BrowserState | None:
    # Workflow blocks that never ran a v1 action (Task V3) register the browser under the run id only.
    # A plain lookup avoids aliasing the task, which would make workflow-run teardown close the state twice.
    browser_state = app.BROWSER_MANAGER.get_for_task(task.task_id)
    if browser_state is None and task.workflow_run_id:
        browser_state = app.BROWSER_MANAGER.get_for_workflow_run(task.workflow_run_id)
    return browser_state


async def resolve_inherited_workflow_task_page(
    browser_state: BrowserState, workflow_run_id: str, support_empty_page: bool = False
) -> Page:
    working_page = await browser_state.get_working_page()
    if not working_page:
        LOG.error(
            "BrowserState has no page",
            workflow_run_id=workflow_run_id,
        )
        raise MissingBrowserStatePage(
            workflow_run_id=workflow_run_id,
            diagnostic=get_browser_state_diagnostic(browser_state),
            detected_at=datetime.now(UTC),
        )

    if working_page.url not in BLANK_WORKFLOW_TASK_URLS or (support_empty_page and working_page.url == "about:blank"):
        return working_page

    if working_page.url not in RECOVERABLE_BLANK_WORKFLOW_TASK_URLS:
        raise InvalidWorkflowTaskURLState(workflow_run_id)

    pages = await browser_state.list_valid_pages()
    for page_index, page in reversed(list(enumerate(pages))):
        if page.url not in BLANK_WORKFLOW_TASK_URLS:
            LOG.warning(
                "Inherited workflow task URL resolved from latest non-blank page",
                workflow_run_id=workflow_run_id,
                blank_url=working_page.url,
                fallback_url=page.url,
                page_index=page_index,
            )
            await browser_state.set_active_page(page)
            return page

    raise InvalidWorkflowTaskURLState(workflow_run_id)


async def lost_external_browser_reason(
    organization_id: str, browser_session_id: str | None, browser_state: BrowserState | None
) -> str | None:
    if not browser_session_id:
        return None
    try:
        row = await app.DATABASE.browser_sessions.get_persistent_browser_session(browser_session_id, organization_id)
    except Exception:
        LOG.warning("Could not read the browser session behind a lost browser", exc_info=True)
        return None
    return external_browser_failure_reason(
        row, browser_connected=browser_state is not None and browser_state.is_connected()
    )


def run_browser_connection_lost_reason(task: Task, browser_state: BrowserState | None) -> str | None:
    """The run's loss fact, looked up by run id when the caller never bound its own reference.

    ``initialize_execution_state`` raises the already-gone browser out of ``execute_step`` before its
    ``browser_state`` local is assigned, so that step's failure reason has only the run id to go on.
    """
    if browser_state is None:
        browser_state = (
            app.BROWSER_MANAGER.get_for_workflow_run(task.workflow_run_id)
            if task.workflow_run_id
            else app.BROWSER_MANAGER.get_for_task(task.task_id)
        )
    return browser_connection_lost_reason(browser_state)


def fail_step_if_browser_already_gone(task: Task, step: Step, browser_state: BrowserState) -> None:
    """Probe liveness and fail the step if the browser is already known to be gone.

    The probe is a local flag read that latches the disconnect diagnostic, so a state nothing upstream
    probed (caller-supplied, or a cached Skyvern-hosted one the manager never reconnects) is still
    caught here. ``check_and_fix_state`` clears the diagnostic whenever it rebuilds, so a latched one
    means every page access this step makes is guaranteed to raise; reconnecting instead (what
    ``block.py`` does at a block boundary) would hand a mid-flow task a blank browser with none of its
    cookies or page state.
    """
    browser_state.is_connected()
    diagnostic = get_browser_state_diagnostic(browser_state)
    if diagnostic is None:
        return
    detected_at = datetime.now(UTC)
    LOG.warning(
        "Browser is already gone; failing the step instead of starting it against a dead browser",
        task_id=task.task_id,
        workflow_run_id=task.workflow_run_id,
        step_order=step.order,
        step_retry=step.retry_index,
        disconnect_reason=diagnostic.reason,
        disconnect_observed_at=diagnostic.disconnect_observed_at.isoformat(),
        disconnect_observation_source=diagnostic.observation_source,
    )
    raise MissingBrowserStatePage(
        task_id=task.task_id,
        workflow_run_id=task.workflow_run_id,
        diagnostic=diagnostic,
        detected_at=detected_at,
        failure_reason="browser_disconnected_before_step",
    )


def should_auto_download_pdf(pdf_src: str) -> bool:
    context = skyvern_context.current()
    if not context:
        return True
    return hashlib.sha256(pdf_src.encode()).hexdigest() not in context.downloaded_pdf_sources


def mark_pdf_source_downloaded(pdf_src: str) -> None:
    context = skyvern_context.current()
    if context:
        context.downloaded_pdf_sources.add(hashlib.sha256(pdf_src.encode()).hexdigest())


_TASKV3_TOOL_ACTION_TYPES = {
    "click": ActionType.CLICK,
    "download": ActionType.CLICK,
    "hover": ActionType.HOVER,
    "press_outside": ActionType.CLICK,
    "drag": ActionType.DRAG,
    "type": ActionType.INPUT_TEXT,
    "select_option": ActionType.SELECT_OPTION,
    "select_combobox": ActionType.SELECT_OPTION,
    "press_key": ActionType.KEYPRESS,
    "file_upload": ActionType.UPLOAD_FILE,
    "navigate": ActionType.GOTO_URL,
    "scroll": ActionType.SCROLL,
    "wait": ActionType.WAIT,
    "solve_captcha": ActionType.SOLVE_CAPTCHA,
    "reload_page": ActionType.RELOAD_PAGE,
    TELL_PAGE_TOOL_NAME: ActionType.EXECUTE_JS,
}


def _store_look_screenshots(step: Step, screenshots: list[bytes]) -> None:
    app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
        step=step, screenshots=screenshots, artifact_type=ArtifactType.SCREENSHOT_LLM
    )


def _taskv3_label_secret_values(task: Task, secret_values: Collection[str]) -> set[str]:
    """Drop-only: the set that decides whether a page-supplied element name is dropped from text that
    leaves the run. Unfloored and blind to the mask-secrets opt-in on purpose -- it reaches no redaction
    path, and a matching name is dropped whole rather than scrubbed, so a 3-char PIN must still match."""
    return (
        set(secret_values)
        | app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(
            task.workflow_run_id, respect_artifact_redaction_flag=False
        )
        | app.WORKFLOW_CONTEXT_MANAGER.secret_values_for_drop_check(task.workflow_run_id)
    )


def _taskv3_row_intention(
    task: Task, round_action: RoundAction, secret_values: set[str], redacted_args: dict[str, Any]
) -> str | None:
    """The persisted label for one v3 action. This frame holds the unfloored drop-check secrets, and a
    failure here is logged without exc_info, so no traceback renderer can print them."""
    if round_action.tool == "navigate":
        # A navigation names no element, so the element-label composer has nothing to say about it:
        # the URL is the whole subject. Read from the already-redacted args, never the raw ones.
        url = redacted_args.get("url")
        if "url" not in redacted_args:
            return "Loaded the page again" if round_action.succeeded else "Tried to load the page again"
        if not isinstance(url, str) or not url:
            return None
        return f"Navigated to {url}" if round_action.succeeded else f"Tried to navigate to {url}"
    try:
        return compose_target_intention(
            round_action.tool,
            round_action.target_name,
            round_action.target_kind,
            _taskv3_label_secret_values(task, secret_values),
            succeeded=round_action.succeeded,
            shown=round_action.target_shown,
            layer=round_action.pressed_layer or ({} if redacted_args.get("press_layer") else None),
        )
    except Exception:
        LOG.warning("task_v3 failed to compose action label", task_id=task.task_id)
        return None


def _taskv3_row_target(task: Task, round_action: RoundAction, secret_values: set[str]) -> ActionTarget | None:
    """The name and the kind behind that label, for the run page. None for a tool that acts on no element."""
    if round_action.tool not in TARGET_VERBS:
        return None
    try:
        facts = target_facts(
            round_action.tool,
            round_action.target_name,
            round_action.target_kind,
            _taskv3_label_secret_values(task, secret_values),
            round_action.target_shown,
        )
    except Exception:
        LOG.warning("task_v3 failed to name an action's target", task_id=task.task_id)
        return None
    return ActionTarget(name=facts.name, kind=facts.kind)


def _taskv3_row_secret_values(workflow_run_id: str | None) -> set[str]:
    """Scrubs model-hidden runtime values such as a magic sign-in link, but never the typed one-time code."""
    secret_values = (
        set(app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(workflow_run_id, exclude_runtime_otp=True))
        if app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(workflow_run_id)
        else set()
    )
    current_context = skyvern_context.current()
    if current_context is None or not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
        return secret_values
    return secret_values | collect_redactable_secret_values({}, otp_values=list(current_context.model_hidden_values))


def _redact_tool_args(
    args: dict[str, Any], secret_values: set[str], placeholder_ids: Collection[str] = ()
) -> dict[str, Any]:
    if not secret_values:
        return args
    return {key: _redact_tool_arg(value, secret_values, placeholder_ids) for key, value in args.items()}


def _redact_tool_arg(value: Any, secret_values: set[str], placeholder_ids: Collection[str] = ()) -> Any:
    # Tool args are bare json.loads output and the builder stringifies scalars, so numbers and nested
    # values are matched as text too (bool/None are left alone). Selector/url are scrubbed as well: a
    # persisted element_id that diverges from the live action beats a secret at rest in the row.
    if isinstance(value, dict):
        return {key: _redact_tool_arg(item, secret_values, placeholder_ids) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_tool_arg(item, secret_values, placeholder_ids) for item in value]
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        # The row records the token the model asked to type, and script generation reads the field
        # name back out of it, so a registered id has to survive verbatim.
        return redact_secrets_from_text(
            str(value), secret_values, boundary_all_lengths=True, placeholder_ids=placeholder_ids
        )
    return value


# Cap on the persisted turn text: actions is a high-traffic table and readers clamp far lower for
# display; a runaway multi-paragraph turn must not become a per-row payload.
_TASKV3_REASONING_MAX_CHARS = 1000
# Same reason, for the outcome line: it can carry two page-supplied URLs (or, when the call reached no
# page, the tool's own error text), and neither a URL nor a tool error has a length bound.
_TASKV3_RESPONSE_MAX_CHARS = 500
# A turn step write sits on the turn's critical path (the create precedes its model call), so a slow database
# costs the run at most this per write instead of stalling it.
_TASKV3_TURN_STEP_WRITE_TIMEOUT_SECONDS = 3
_V3_SCREENSHOT_PAINT_TIMEOUT_SECONDS = 3
_V3_SCREENSHOT_PAINT_PROBE_TIMEOUT_SECONDS = 0.5
_V3_SCREENSHOT_PAINT_RUN_BUDGET_SECONDS = 6.0
_V3_START_SCREENSHOT_TIMEOUT_SECONDS = 15


def _taskv3_row_response(outcome: dict[str, Any]) -> str | None:
    """The persisted outcome of one v3 action: where it asked to go, where it landed, and what the page
    answered. Reads only the keys it knows (see ACTION_OUTCOME_DATA_KEY), so a tool reporting something
    else leaves the row's response empty rather than printing a shape nobody can read."""
    requested = outcome.get("requested_url") if isinstance(outcome.get("requested_url"), str) else None
    landed = outcome.get("url") if isinstance(outcome.get("url"), str) else None
    where = requested or landed or ""
    # The navigate tool says whether it was redirected, decided on the actual addresses. An older row has only the two
    # shown addresses, compared canonically so a landing that only re-spells the request is not rendered as a move.
    redirected = outcome.get("redirected")
    if not isinstance(redirected, bool):
        redirected = bool(requested and landed and canonical_url(landed) != canonical_url(requested))
    if requested and landed and redirected:
        where = f"{requested} -> {landed}"
    notes: list[str] = []
    status = outcome.get("http_status")
    if isinstance(status, int):
        notes.append(f"HTTP {status}")
    transitioned = outcome.get("page_transitioned")
    if isinstance(transitioned, bool):
        notes.append("page changed" if transitioned else "same page")
    if not where:
        return ", ".join(notes) or None
    return f"{where} ({', '.join(notes)})" if notes else where


# Block-engine to run-type labels for the "Task duration metrics" discriminator (SKY-15499):
# workflow-block tasks have no task_runs row, so the block's resolved engine stands in.
_RUN_TYPE_BY_ENGINE: dict[RunEngine, str] = {
    RunEngine.skyvern_v1: "task_v1",
    RunEngine.skyvern_v2: "task_v2",
    RunEngine.skyvern_v3: "task_v3",
    RunEngine.openai_cua: "openai_cua",
    RunEngine.anthropic_cua: "anthropic_cua",
    RunEngine.ui_tars: "ui_tars",
}
_ENGINE_BY_RUN_TYPE = {run_type: engine for engine, run_type in _RUN_TYPE_BY_ENGINE.items()}


_PAGE_FINGERPRINT_PROBE_JS = (
    "(maskTicks) => {" + OTP_INPUT_PRIVACY_JS + " if (!document.body) return '0'; let h = 0; let v = 0; let elems = 0;"
    " const mix = (str, seed) => { let x = seed;"
    " for (let i = 0; i < str.length; i++) x = (Math.imul(x, 31) + str.charCodeAt(i)) | 0; return x; };"
    # Our tools' markers (act and pre-click marks, menu and close numbering) and observe's minted handles outlive the
    # action, so a page that never moved would still hash differently the first time a tool touches it: the stall
    # detector reads that as progress and the action-effect check as an effect. Page-authored data-tv3 values stay
    # significant, as in loop.py's canonicalization. OTP bookkeeping attributes are ignored for the same reason.
    " const scrub = (s) => s.replace(/ data-(?:tv3-(?:act|catcher|cellgrid|codebox|collateral|cover|ctl|dateseg"
    "|filter-base|focus|liveparent|look|menu|menu-scroller|pick|popup-filter|pre|prerow|sugg|sugglist)"
    '|skyvern-otp-[^\\s=]+)="[^"]*"'
    "| data-tv3=\"t\\d+(?:-\\d+)?\"/gi, '');"
    # Each sample scores every element's own text, capped at 2: +1 when rewritten, -1 when unchanged, 0 when it grew.
    # From 2 until back at 0 it is a ticker, and the settle check (maskTicks) ignores a ticker's change only to a
    # text whose digit-masked shape it has shown before (a countdown, a clock or a carousel, never a new word),
    # decided whole on the sample where the text changed, so a still page hashes the same on every sample.
    " let seen = window.__tv3_settle_text;"
    " if (!(seen instanceof WeakMap)) seen = window.__tv3_settle_text = new WeakMap();"
    " const own = (n) => { let t = ''; for (const c of n.childNodes) if (c.nodeType === 3) t += c.nodeValue; return t; };"
    " const walk = (root) => { const html = scrub(otpSafeHtml(root, true)); let text = 0;"
    " const all = root.querySelectorAll('*'); elems += all.length;"
    " for (const el of [root, ...all]) { const t = own(el); const r = seen.get(el); if (!r && !t.trim()) continue;"
    " const shape = t.replace(/[0-9]+/g, '#');"
    " let moved = false;"
    " if (!r) seen.set(el, { t: t, n: 0, s: new Set([shape]) }); else if (r.t === t) r.n = Math.max(0, r.n - 1);"
    " else { r.n = t.length > r.t.length && t.startsWith(r.t.slice(0, -3)) ? 0 : Math.min(2, r.n + 1); r.t = t;"
    " moved = true; }"
    " if (r) { r.k = r.n >= 2 || (!!r.k && r.n > 0); if (moved) r.m = r.k && r.s.has(shape); }"
    " if (!(r && r.m)) text = mix('|' + t, text);"
    " if (r && r.s.size < 16) r.s.add(shape); }"
    " h = mix(maskTicks ? ('>' + html + '<').replace(/>[^<]*</g, '><') + ':' + text : html, h);"
    " for (const el of root.querySelectorAll('input, textarea, select'))"
    " v = mix((isOtpInputValueSecret(el) ? '*' : String(el.value || '')) + '|' + (el.checked === true ? '1' : '0'), v);"
    " for (const el of all) { if (el.shadowRoot) walk(el.shadowRoot); } };"
    " walk(document.body);"
    " return h + ':' + elems + ':' + v; }"
)


def _taskv3_action_for_tool_call(
    tool_name: str,
    args: dict[str, Any],
    *,
    target: ActionTarget | None = None,
    field_type: str | None = None,
    sent_form: bool | None = None,
    holds_hidden_value: bool | None = None,
    **fields: Any,
) -> Action:
    """Build the Action a v3 tool call persists as, carrying the fields its typed subclass requires so
    the row hydrates as that subclass instead of falling back to base Action on every read."""
    selector = str(args.get("selector") or "")
    if tool_name == "click":
        return ClickAction(element_id=selector, target=target, sent_form=sent_form, **fields)
    if tool_name == "download":
        return ClickAction(element_id=selector, download=True, target=target, sent_form=sent_form, **fields)
    if tool_name == "hover":
        return HoverAction(element_id=selector, target=target, **fields)
    if tool_name == "press_outside":
        return ClickAction(element_id="", sent_form=None if args.get("press_layer") else False, **fields)
    if tool_name == "drag":
        return DragAction(element_id=selector, target=target, **fields)
    if tool_name == "type":
        return InputTextAction(
            element_id=selector,
            text=str(args.get("text") or ""),
            field_type=field_type or UNREAD_FIELD_TYPE,
            target=target,
            sent_form=sent_form,
            **fields,
        )
    if tool_name in ("select_option", "select_combobox"):
        label, value = args.get("label"), args.get("value")
        option = SelectOption(label=None if label is None else str(label), value=None if value is None else str(value))
        return SelectOptionAction(
            element_id=selector, option=option, target=target, holds_hidden_value=holds_hidden_value, **fields
        )
    if tool_name == "press_key":
        key = args.get("key")
        return KeypressAction(keys=[str(key)] if key else [], sent_form=sent_form, **fields)
    if tool_name == "file_upload":
        return UploadFileAction(element_id=selector, file_url=str(args.get("file") or ""), target=target, **fields)
    if tool_name == "navigate":
        return GotoUrlAction(url=str(args["url"] or ""), **fields) if "url" in args else ReloadPageAction(**fields)
    if tool_name == TELL_PAGE_TOOL_NAME:
        return ExecuteJsAction(js_code="", **fields)
    if tool_name == "reload_page":
        # fields carries reasoning=turn_reasoning; popped to avoid a duplicate kwarg. Loop-injected
        # reloads always set a "reason" arg, so the turn-text fallback is future-proofing only.
        turn_reasoning = fields.pop("reasoning", None)
        reload_reason = str(args.get("reason") or "") or (turn_reasoning or "")
        return ReloadPageAction(reasoning=reload_reason, **fields)
    if tool_name == "finish":
        # The finish verdict is v1's complete/terminate decision: its own stated reason outranks the
        # turn prose (same pop pattern as reload_page).
        turn_reasoning = fields.pop("reasoning", None)
        finish_reason = str(args.get("reason") or "") or (turn_reasoning or "")
        if str(args.get("status") or "") == "completed":
            return CompleteAction(reasoning=finish_reason, **fields)
        return TerminateAction(reasoning=finish_reason, **fields)
    return Action(action_type=_TASKV3_TOOL_ACTION_TYPES.get(tool_name, ActionType.CLICK), **fields)


class _PromptCeilingExceeded(Exception):
    """Internal signal that the cached split prompt needs the full-render fallback."""


EXTRACT_ACTION_PROMPT_NAME = "extract-actions"
EXTRACT_ACTION_CACHE_KEY_PREFIX = f"{EXTRACT_ACTION_TEMPLATE}-static"

# Exception types that indicate an LLM-specific step failure (context window, provider errors,
# unusable responses).
# Used by summary_failure_reason_for_max_retries to distinguish LLM failures from browser/runtime crashes.
_LLM_STEP_EXCEPTIONS = frozenset(
    {
        "SkyvernContextWindowExceededError",
        "LLMProviderError",
        "LLMProviderErrorRetryableTask",
        "LLMResponseMissingActionsError",
    }
)

# Typed step failures that are an expected outcome: step_exception carries them to the run record and the failure
# summary, so agent_step logs them at warning instead of paging as an unexpected error.
_EXPECTED_STEP_FAILURES = (FailedToReloadPage, LLMResponseMissingActionsError)


def _llm_error_category(reasoning: str) -> list[dict]:
    return [{"category": FailureCategory.LLM_ERROR.value, "confidence_float": 0.9, "reasoning": reasoning}]


def _append_mapped_category_errors(
    errors: list[UserDefinedError],
    categories: list[dict[str, Any]],
    error_code_mapping: dict[str, str] | None,
    rejected_category_names: list[str],
) -> None:
    error_codes = {error.error_code for error in errors}
    category_names = [category.get("category") for category in categories]
    category_names.extend(rejected_category_names)
    for category_name in category_names:
        if not isinstance(category_name, str) or category_name.upper() in FailureCategory.__members__:
            continue
        error_code = resolve_error_code_mapping_key(category_name, error_code_mapping)
        if error_code and error_code not in error_codes:
            errors.append(
                UserDefinedError(
                    error_code=error_code,
                    reasoning=f"{error_code}: {(error_code_mapping or {})[error_code]}",
                    confidence_float=1.0,
                )
            )
            error_codes.add(error_code)


def _require_actions_payload(json_response: dict[str, Any]) -> list[Any]:
    actions_payload = json_response.get("actions")
    if not isinstance(actions_payload, list):
        raise LLMResponseMissingActionsError(list(json_response.keys()))
    return actions_payload


def _terminate_action_from_llm_error_code(
    task: Task, step: Step, json_response: dict[str, Any]
) -> TerminateAction | None:
    # The model sometimes names a mapped error code in a top-level "error" object and plans no
    # actions instead of emitting TERMINATE; retrying that page only burns the step budget.
    llm_error = json_response.get("error")
    if not isinstance(llm_error, dict):
        return None
    error_code = resolve_error_code_mapping_key(
        llm_error.get("code"), task.error_code_mapping
    ) or resolve_error_code_mapping_key(llm_error.get("error_code"), task.error_code_mapping)
    if error_code is None:
        return None
    # The customer's own description, never model text: the model can echo a secret typed earlier in the run.
    reasoning = f"{error_code}: {(task.error_code_mapping or {})[error_code]}"
    # Skyvern resolved this code against the mapping itself, so it is marked Skyvern-attached:
    # handle_terminate_action keeps those through its re-extraction instead of replacing them.
    error = SkyvernDefinedError(error_code=error_code, reasoning=reasoning).to_user_defined_error()
    return TerminateAction(
        organization_id=task.organization_id,
        workflow_run_id=task.workflow_run_id,
        task_id=task.task_id,
        step_id=step.step_id,
        step_order=step.order,
        action_order=0,
        reasoning=reasoning,
        intention=reasoning,
        errors=[error],
    )


def _model_is_abandoning_verification(json_response: dict[str, Any]) -> bool:
    """True when the actions that will actually execute are a pure give-up (TERMINATE or WAIT).

    Classifies on the executed batch, dropping WAIT from a mixed batch exactly as
    _execute_step_actions does, so [WAIT, TERMINATE] is abandonment while [WAIT, CLICK] is not.
    """
    raw_actions = json_response.get("actions")
    if not isinstance(raw_actions, list) or not raw_actions:
        return False
    action_types = {str(action.get("action_type") or "").upper() for action in raw_actions if isinstance(action, dict)}
    # Drop WAIT exactly as the executor does for a mixed batch; keep it for an all-WAIT batch.
    effective = (action_types - {ActionType.WAIT.name}) or action_types
    return effective == {ActionType.TERMINATE.name} or effective == {ActionType.WAIT.name}


# Phrases the verifier / validator LLMs use when they rely on exact-string
# matching rather than semantic interpretation. Tagging reasoning text as
# "literal" vs "semantic" gives us a post-hoc signal for how often the LLM
# narrow-matches on a criterion or goal — queryable via the
# validation.reasoning_kind / verification.reasoning_kind span attributes.
# The heuristic is imperfect by design; its purpose is a rough trend
# indicator across the copilot-v2 cohort and other callers.
_LITERAL_REASONING_SIGNALS: tuple[str, ...] = (
    "exact",
    "literal",
    "verbatim",
    "word-for-word",
    "word for word",
)


def _classify_reasoning_kind(reasoning: str | None) -> str:
    """Classify a verifier / validator LLM's reasoning text as ``"literal"``
    (relied on exact-string matching) or ``"semantic"``.

    Shared between ``record_validation_span_attrs`` (validation-block step
    spans) and ``record_verification_span_attrs`` (``complete_verify`` spans).
    The keyword heuristic is imperfect by design — its purpose is a rough
    trend signal, not a truth oracle.
    """
    text = (reasoning or "").lower()
    return "literal" if any(s in text for s in _LITERAL_REASONING_SIGNALS) else "semantic"


def _generate_multi_field_totp_hint(expected_digits: int) -> str:
    return "".join(secrets.choice(string.digits) for _ in range(expected_digits))


def _code_for_prompt(task: Task, code: str, scraped_page: ScrapedPage | None) -> str:
    """What the model gets for ``code``: the code itself, unless a person typed it in the app."""
    placeholder = app.WORKFLOW_CONTEXT_MANAGER.code_for_model(task.workflow_run_id, code)
    characters = skyvern_context.strip_multi_field_totp_code_separators(code)
    if placeholder == code or scraped_page is None or not re.fullmatch(r"[0-9A-Za-z]{2,10}", characters):
        return placeholder
    part_sizes = code_part_sizes(scraped_page, len(characters))
    if not part_sizes:
        return placeholder
    # The same code gets the same invented one in the whole run, so that the model sees that it has typed it already.
    invented = random.Random(placeholder)
    stand_in = characters
    while stand_in == characters:
        digits, letters = invented.sample(string.digits, 10), invented.sample(string.ascii_uppercase, 26)
        stand_in = "".join(digits.pop() if character.isdigit() else letters.pop() for character in characters)
    context = skyvern_context.ensure_context()
    context.register_secret_value(stand_in)
    context.typed_codes_in_parts[task.task_id] = TypedCodeInParts(characters, stand_in, part_sizes)
    return stand_in


def _multi_field_totp_credential_entries(payload: Any) -> Iterator[dict[str, Any]]:
    if isinstance(payload, dict):
        if "totp" in payload:
            yield payload
        for value in payload.values():
            yield from _multi_field_totp_credential_entries(value)
    elif isinstance(payload, list):
        for value in payload:
            yield from _multi_field_totp_credential_entries(value)


def _replace_multi_field_totp_code(
    value: Any,
    code: str | None,
    hint: str,
    *,
    rejection: MultiFieldTotpRejection | None = None,
    mask_values: Collection[str] = (),
) -> Any:
    if (
        code
        and skyvern_context.strip_multi_field_totp_code_separators(hint)
        == skyvern_context.strip_multi_field_totp_code_separators(code)
    ) or (rejection is not None and hashlib.sha256(hint.encode()).hexdigest() in rejection.delivered_code_hashes):
        hint = "*" * (rejection.expected_digits if rejection else len(hint))
    if isinstance(value, str):
        forms = set(mask_values)
        if code:
            forms.add(code)
        return skyvern_context.mask_multi_field_totp_text(
            value,
            hashes=rejection.delivered_code_hashes if rejection else (),
            expected_digits=rejection.expected_digits if rejection else 0,
            raw_forms=forms,
            replacement=hint,
        )
    if isinstance(value, dict):
        return {
            key: _replace_multi_field_totp_code(item, code, hint, rejection=rejection, mask_values=mask_values)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _replace_multi_field_totp_code(item, code, hint, rejection=rejection, mask_values=mask_values)
            for item in value
        ]
    return value


def _plan_without_unresolved_code_entry(
    task: Task, json_response: dict[str, Any], otp_value: OTPValue | None
) -> dict[str, Any]:
    """Drop a plan that would type into the code field when no code of the expected type resolved.

    The planner writes a placeholder ("OTP code from email") into its own input_text action and
    relies on the resolver to replace it, so returning that plan verbatim submits the placeholder.
    A plan that only clicks or waits is still the right move and is returned untouched.
    """
    planned_actions = json_response.get("actions")
    if not isinstance(planned_actions, list) or not any(
        isinstance(action, dict) and str(action.get("action_type", "")).upper() == ActionType.INPUT_TEXT.value.upper()
        for action in planned_actions
    ):
        return json_response
    LOG.warning(
        "No verification code resolved; dropping the plan that would have typed into the code field",
        task_id=task.task_id,
        workflow_run_id=task.workflow_run_id,
        resolved_otp_type=otp_value.get_otp_type().value if otp_value else None,
    )
    return {**json_response, "actions": []}


def _replace_multi_field_totp_prompt_code(
    task_id: str, prompt_kwargs: dict[str, Any], *, rejection: MultiFieldTotpRejection | None = None
) -> dict[str, Any]:
    """Replace standalone external codes in prompt text, preserving URLs, history, and error mappings."""
    context = skyvern_context.ensure_context()
    attempt = context.multi_field_totp.get(task_id)
    rejection = rejection or context.multi_field_totp_rejections.get(task_id)
    cached_code = (
        context.totp_codes.get(f"{task_id}_totp_cache") if attempt and attempt.code_source == "external" else None
    )
    hint = attempt.hint_code if attempt else None
    if rejection is not None and not hint:
        hint = rejection.hint_code or "*" * rejection.expected_digits
    mask_values = (
        context.multi_field_totp_mask_values.get(task_id, set())
        if rejection is not None or attempt is not None
        else context.multi_field_totp_prompt_values.get(task_id, set())
    )
    if not hint and mask_values:
        hint = "*"
    if not hint or not (cached_code or rejection or mask_values):
        return prompt_kwargs
    context.register_secret_value(cached_code)
    return {
        key: value
        if key in {"current_url", "starting_url", "action_history", "error_code_mapping_str"}
        else _replace_multi_field_totp_code(value, cached_code, hint, rejection=rejection, mask_values=mask_values)
        for key, value in prompt_kwargs.items()
    }


def _mask_multi_field_totp_rejection_digits(value: str | None) -> str:
    return re.sub(r"[0-9]", "*", value or "")


_OTP_RESEND_UNANSWERED_REASON = (
    "A new one-time code was requested, but no new code arrived before the page load timeout. "
    "The earlier code was not entered again."
)


def _external_otp_use(context: SkyvernContext, task_id: str) -> ExternalOTPUse | None:
    """The task's entered external codes, unless the current code group takes a seed-generated TOTP."""
    use = context.external_otp_uses.get(task_id)
    attempt = context.multi_field_totp.get(task_id)
    return None if use is None or (attempt is not None and attempt.code_source != "external") else use


async def _external_otp_action_kind(
    page: Page, scraped_page: ScrapedPage, use: ExternalOTPUse, action: Action
) -> Literal["submit", "resend"] | None:
    """Whether the action is a click or Enter on the code group's own submit or resend control."""
    if not isinstance(action, (ClickAction, KeypressAction)):
        return None
    try:
        return await one_time_code_dispatch_kind(
            page,
            scraped_page,
            use.expected_digits,
            element_id=action.element_id if isinstance(action, ClickAction) else None,
            keys=action.keys if isinstance(action, KeypressAction) else None,
        )
    except Exception as exc:
        # A control that cannot be tied to the group keeps the ordinary click semantics.
        LOG.debug("Unable to tie an action to the one-time code group", error_type=type(exc).__name__)
        return None


async def _guard_external_otp_dispatch(
    context: SkyvernContext, task_id: str, page: Page, scraped_page: ScrapedPage, action: Action
) -> tuple[Literal["submit", "resend"] | None, ActionFailure | None]:
    """A press of the group's submit control runs once per entered code; its resend control once per press."""
    use = _external_otp_use(context, task_id)
    kind = await _external_otp_action_kind(page, scraped_page, use, action) if use is not None else None
    if use is None or kind is None or (kind == "submit" and use.current_code_hash is None):
        return None, None
    assert isinstance(action, (ClickAction, KeypressAction))
    if kind == "submit" and use.current_code_hash in use.submitted_code_hashes:
        LOG.info("Refused to press submit again for the same one-time code", task_id=task_id)
        refusal = ActionFailure(
            SkyvernException("The submit control was already pressed for this one-time code."),
            stop_execution_on_failure=False,
        )
        return kind, refusal
    action.repeat = 1
    if kind == "submit" and use.current_code_hash is not None:
        # Recorded before the press and undone only if the press is known not to have reached the page.
        use.submitted_code_hashes = use.submitted_code_hashes | {use.current_code_hash}
    return kind, None


def _note_external_otp_dispatch(
    context: SkyvernContext,
    task_id: str,
    kind: Literal["submit", "resend"],
    results: list[ActionResult],
    dispatched_at: datetime,
) -> None:
    use = context.external_otp_uses.get(task_id)
    if use is None:
        return
    effect = otp_dispatch_effect.get()
    if kind == "submit" and effect is None and not (results and results[-1].success) and use.current_code_hash:
        use.submitted_code_hashes = use.submitted_code_hashes - {use.current_code_hash}
    elif kind == "resend" and effect == "dispatched":
        # The press reached the page, even if the action then failed or was cancelled: one fetch is authorized.
        use.resend_requested_at = dispatched_at
        use.resend_attempted = True
        context.pop_totp_code(task_id)
        context.totp_codes.pop(f"{task_id}_totp_cache", None)
        LOG.info("Requested a new one-time code", task_id=task_id)


def _external_otp_terminal_plan(
    task: Task, step: Step, json_response: dict[str, Any], use: ExternalOTPUse
) -> "ReplacedOTPPlan":
    errors = (
        [OTPOutcomeUnconfirmedError(reasoning=use.terminal_reasoning).to_user_defined_error()]
        if use.terminal_error_code and use.terminal_reasoning
        else []
    )
    return ReplacedOTPPlan(
        json_response,
        [
            TerminateAction(
                reasoning=use.terminal_reasoning,
                intention=use.terminal_reasoning,
                errors=errors,
                organization_id=task.organization_id,
                workflow_run_id=task.workflow_run_id,
                task_id=task.task_id,
                step_id=step.step_id,
                step_order=step.order,
                action_order=0,
            )
        ],
    )


async def _fetch_reissued_external_otp(
    task: Task, context: SkyvernContext, use: ExternalOTPUse, requested_at: datetime, page_url: str
) -> bool:
    """The one bounded fetch a dispatched resend authorizes. It does not prove the site sent a code: it only
    accepts a code not entered before, delivered after the press. A same-digit new code cannot be told apart."""
    if task.organization_id is None or not (task.totp_verification_url or task.totp_identifier):
        return False
    workflow_run = (
        await app.DATABASE.workflow_runs.get_workflow_run(task.workflow_run_id) if task.workflow_run_id else None
    )
    try:
        otp_value = await poll_otp_value(
            organization_id=task.organization_id,
            task_id=task.task_id,
            workflow_id=workflow_run.workflow_id if workflow_run else None,
            workflow_run_id=task.workflow_run_id,
            workflow_permanent_id=workflow_run.workflow_permanent_id if workflow_run else None,
            otp_request_id=task.otp_request_id,
            totp_verification_url=task.totp_verification_url,
            totp_identifier=task.totp_identifier,
            created_after=requested_at,
            expected_otp_type=OTPType.TOTP,
            max_wait_seconds=settings.BROWSER_LOADING_TIMEOUT_MS / 1000,
            person_max_wait_seconds=settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS * 60,
            rejected_code_hash=use.current_code_hash,
            multi_field_expected_digits=use.expected_digits,
            page_url=page_url,
            otp_caller="agent_resend",
        )
    except (NoTOTPVerificationCodeFound, FailedToGetTOTPVerificationCode):
        otp_value = None
    if (
        otp_value is None
        or otp_value.from_credential_seed
        or context.external_otp_code_used(task.task_id, otp_value.value)
    ):
        LOG.info("No new one-time code arrived after the resend", task_id=task.task_id)
        return False
    context.register_secret_value(otp_value.value)
    attempt = context.multi_field_totp.get(task.task_id)
    if attempt is not None:
        context.reset_attempt(task.task_id)
        attempt.external_code_obtained_at = time.time()
    context.totp_codes[f"{task.task_id}_totp_cache"] = otp_value.value
    LOG.info("Accepted a new one-time code after the resend", task_id=task.task_id)
    return True


async def _plan_has_work_besides_reentry(
    page: Page,
    scraped_page: ScrapedPage,
    use: ExternalOTPUse,
    attempt: MultiFieldTotpAttempt | None,
    actions: list[Action],
) -> bool:
    """Whether the plan does anything besides typing an entered code again or pressing submit again for it."""
    reentry = _multi_field_totp_action_indices(actions, attempt, allow_partial=True) if attempt is not None else set()
    for index, action in enumerate(actions):
        if index in reentry or action.action_type in (ActionType.WAIT, ActionType.NULL_ACTION):
            continue
        if isinstance(action, InputTextAction) and attempt is not None and action.text == attempt.hint_code:
            continue
        if (
            use.current_code_hash in use.submitted_code_hashes
            and await _external_otp_action_kind(page, scraped_page, use, action) == "submit"
        ):
            continue
        return True
    return False


async def _external_otp_reuse_plan(
    agent: "ForgeAgent",
    task: Task,
    step: Step,
    scraped_page: ScrapedPage,
    browser_state: BrowserState,
    json_response: dict[str, Any],
) -> "ReplacedOTPPlan | None":
    """When the plan asks for a code and only an entered one is available, never fetch or type it again.

    The plan's other actions still run. If repeating the code is all it can do, the step waits within the
    entry's page-load budget; then the normal completion check decides between completed and unconfirmed.
    """
    context = skyvern_context.current()
    use = _external_otp_use(context, task.task_id) if context else None
    if context is None or use is None:
        return None
    if use.terminal_reasoning is not None:
        return _external_otp_terminal_plan(task, step, json_response, use)
    if use.resend_requested_at is not None:
        requested_at, use.resend_requested_at = use.resend_requested_at, None
        await _fetch_reissued_external_otp(task, context, use, requested_at, scraped_page.url)
    cached = context.totp_codes.get(f"{task.task_id}_totp_cache")
    if not json_response.get("place_to_enter_verification_code") or (
        cached and not context.external_otp_code_used(task.task_id, cached)
    ):
        return None
    page = await browser_state.must_get_working_page()
    actions = parse_actions(task, step.step_id, step.order, scraped_page, _require_actions_payload(json_response))
    stamp_parsed_actions(actions)
    attempt = context.multi_field_totp.get(task.task_id)
    if await _plan_has_work_besides_reentry(page, scraped_page, use, attempt, actions):
        return ReplacedOTPPlan(json_response, actions)
    if use.deadline is not None and time.monotonic() < use.deadline:
        return ReplacedOTPPlan(
            json_response,
            [
                NullAction(
                    reasoning="The one-time code was already entered; waiting for the page to respond.",
                    organization_id=task.organization_id,
                    workflow_run_id=task.workflow_run_id,
                    task_id=task.task_id,
                    step_id=step.step_id,
                    step_order=step.order,
                    action_order=0,
                )
            ],
        )
    completion = await agent.check_user_goal_complete(
        page=page, scraped_page=scraped_page, task=task, step=step, verification_trigger="periodic_after_step"
    )
    if isinstance(completion, CompleteAction):
        completion.organization_id = task.organization_id
        completion.workflow_run_id = task.workflow_run_id
        completion.task_id = task.task_id
        completion.step_id = step.step_id
        completion.step_order = step.order
        completion.action_order = 0
        return ReplacedOTPPlan(json_response, [completion])
    use.terminal_error_code = OTPOutcomeUnconfirmedError.model_fields["error_code"].default
    use.terminal_reasoning = (
        _OTP_RESEND_UNANSWERED_REASON if use.resend_attempted else OTPOutcomeUnconfirmedError().reasoning
    )
    LOG.info("One-time code outcome unconfirmed", task_id=task.task_id, step_id=step.step_id)
    return _external_otp_terminal_plan(task, step, json_response, use)


def _planner_confirmed_verification_code_intent(json_response: dict[str, Any]) -> bool:
    return (
        json_response.get("place_to_enter_verification_code") is True
        and json_response.get("should_enter_verification_code") is True
    )


def _multi_field_totp_action_indices(
    actions: Sequence[Action | dict[str, Any]],
    attempt: MultiFieldTotpAttempt,
    *,
    allow_partial: bool = False,
) -> set[int]:
    expected_value = attempt.hint_code
    if not expected_value or not expected_value.isdigit() or len(expected_value) != attempt.expected_digits:
        return set()
    box_indices = {element_id: index for index, element_id in enumerate(attempt.box_element_ids)}
    group_actions: list[tuple[int, int, str]] = []
    for action_index, action in enumerate(actions):
        if isinstance(action, dict):
            if str(action.get("action_type") or "").upper() != ActionType.INPUT_TEXT.value.upper():
                continue
            element_id = action.get("element_id") or action.get("id")
            text = action.get("text")
        elif isinstance(action, InputTextAction):
            element_id = action.element_id
            text = action.text
        else:
            continue
        if isinstance(element_id, str) and element_id in box_indices:
            group_actions.append((box_indices[element_id], action_index, text if isinstance(text, str) else ""))

    if not group_actions:
        return set()
    if not all(
        text == expected_value or (box_index < len(expected_value) and text == expected_value[box_index])
        for box_index, _, text in group_actions
    ):
        return set()
    if (
        allow_partial
        or any(text == expected_value for _, _, text in group_actions)
        or sorted(box_index for box_index, _, _ in group_actions) == list(range(attempt.expected_digits))
    ):
        return {action_index for _, action_index, _ in group_actions}
    # Without explicit verification intent, a matching digit in one box could arm a PIN entry.
    return set()


def _maybe_arm_multi_field_totp(action: Action, task_id: str, *, carries_expected_value: bool) -> bool:
    if action.action_type != ActionType.INPUT_TEXT:
        return False
    action.totp_timing_info = None
    context = skyvern_context.current()
    attempt = context.multi_field_totp.get(task_id) if context else None
    if (
        attempt is not None
        and action.element_id in attempt.box_element_ids
        and not carries_expected_value
        and skyvern_context.is_multi_field_totp_candidate(action.text, task_id)
    ):
        action.totp_timing_info = {"is_totp_sequence": True, "blocked_candidate": True}
        return False
    if context is None or not carries_expected_value:
        return False
    attempt = context.multi_field_totp.get(task_id)
    if attempt is None or action.element_id not in attempt.box_element_ids:
        return False
    if action.skyvern_element_data is not None:
        action.skyvern_element_data = redact_multi_field_totp_element_data(action.skyvern_element_data)
    action.totp_timing_info = {
        "is_totp_sequence": True,
        "action_index": attempt.box_element_ids.index(action.element_id),
        "box_element_ids": list(attempt.box_element_ids),
        "code_source": attempt.code_source,
    }
    return True


def block_credential_parameter_keys(task_block: BaseTaskBlock | None, workflow_run_id: str | None) -> list[str] | None:
    """The originating block's linked credential parameter keys — the only credentials a task
    created from that block may draw an OTP from (SKY-15181). None (no block, no run context, or a
    script-mode run) means unrestricted: bare tasks and cached scripts keep the run-scoped legacy
    behavior."""
    if task_block is None or not workflow_run_id:
        return None
    context = skyvern_context.current()
    if context is not None and context.script_mode:
        # Script-built blocks are constructed without parameters=, so deriving from them would
        # yield an empty scope that silently disables credential-TOTP for cached-script logins.
        return None
    if not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        # A block-originated task always executes inside a registered run context; if it is ever
        # missing, fail closed (no credential-TOTP) rather than open to the whole run's credentials.
        return []
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    return [
        parameter.key
        for parameter in task_block.parameters
        if workflow_run_context.is_registered_credential_parameter_key(parameter.key)
    ]


def confines_task_credentials_to_saved_sites(task: Task, task_block: BaseTaskBlock | None) -> bool:
    return task_block is not None and app.AGENT_FUNCTION.confine_task_credentials_to_saved_sites(task) is True


def _live_codes_now(totp: pyotp.TOTP) -> list[str]:
    return live_totp_codes(totp, now=time.time())


def _represent_literals_as_new_placeholders(
    workflow_run_context: WorkflowRunContext, payload: Any
) -> tuple[Any, frozenset[str]]:
    """``payload`` with each value equal to a secret replaced by a newly registered placeholder, and those tokens."""
    minted: dict[str, str] = {}

    def swap(value: Any) -> Any:
        if isinstance(value, str):
            if workflow_run_context.find_secret_placeholder_for_value(value) is None:
                return value
            # The page that such text has to match shows no placeholder.
            if workflow_run_context.is_text_made_from_usernames(value):
                return value
            if value not in minted:
                minted[value] = workflow_run_context.register_secret_form(value, value)
            return minted[value]
        if isinstance(value, dict):
            return {key: swap(item) for key, item in value.items()}
        if isinstance(value, list):
            return [swap(item) for item in value]
        return value

    return swap(payload), frozenset(minted.values())


def hold_run_secrets_back(workflow_run_id: str | None, release_guard: CredentialReleaseGuard | None) -> None:
    """Scrub every run credential's password from the model's view of tool output, and have the guard judge it and
    each live code of the credential's seed in every written value, as text read off a page and typed back would be."""
    keys = run_credential_parameter_keys(workflow_run_id)
    if not workflow_run_id or not keys:
        return
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    passwords: list[str] = []
    seeds: dict[str, pyotp.TOTP] = {}
    for key in keys:
        fields = workflow_run_context.get_value_or_none(key)
        placeholder = fields.get("password") if isinstance(fields, dict) else None
        password = (
            workflow_run_context.get_original_secret_value_or_none(placeholder)
            if isinstance(placeholder, str)
            else None
        )
        if isinstance(password, str) and password:
            passwords.append(password)
        totp_placeholder = fields.get("totp") if isinstance(fields, dict) else None
        # Read from the store directly: the resolver raises on a placeholder-shaped key it does not hold.
        seed = (
            workflow_run_context.secrets.get(workflow_run_context.totp_secret_value_key(totp_placeholder))
            if isinstance(totp_placeholder, str)
            else None
        )
        totp = parse_totp_config(seed) if isinstance(seed, str) else None
        if totp is not None:
            seeds[key] = totp
    if release_guard is not None:
        release_guard.hold_typed_literals(passwords)
        for key, totp in seeds.items():
            release_guard.hold_codes(key, functools.partial(_live_codes_now, totp))
    context = skyvern_context.current()
    if context is None:
        return
    for password in passwords:
        # A short value stays visible: replacing it as a substring would corrupt unrelated page text.
        if len(password) >= SECRET_SUBSTRING_MIN_LENGTH:
            context.hide_from_model_in_any_escape(password)


def run_credential_parameter_keys(workflow_run_id: str | None) -> list[str]:
    """Every credential parameter registered in the run, whatever a block lists or the run's mode."""
    if not workflow_run_id or not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return []
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    return [
        key
        for key in workflow_run_context.parameters
        if workflow_run_context.is_registered_credential_parameter_key(key)
    ]


def recovery_credential_release_guard(
    task: Task,
    parameter_keys: Sequence[str] | None,
    *,
    enforce_vault_sites: bool,
    refuse_siteless: bool = False,
) -> CredentialReleaseGuard | None:
    """Arm a workflow-owned recovery's or a confined block's credentials against their saved sites, as the
    code block arms its own before running; None when no credential has a site to compare against, unless
    ``refuse_siteless`` arms such a credential to be refused everywhere."""
    if not parameter_keys or not task.workflow_run_id:
        return None
    if not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(task.workflow_run_id):
        return None
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(task.workflow_run_id)
    guard = CredentialReleaseGuard(workflow_run_id=task.workflow_run_id, block_label=task.title)

    def secrets_of(key: str) -> list[Any]:
        fields = workflow_run_context.get_value_or_none(key)
        if not isinstance(fields, dict):
            return []
        return [
            workflow_run_context.get_original_secret_value_or_none(placeholder)
            for field, placeholder in fields.items()
            if field not in NON_SECRET_CREDENTIAL_FIELDS
        ]

    def arm(key: str, secrets: list[Any]) -> list[ArmedSecret]:
        return guard.arm_login(
            secrets,
            key,
            tested_url=workflow_run_context.credential_tested_urls.get(key),
            vault_sites=workflow_run_context.bitwarden_login_sites.get(key),
            enforce_vault_sites=enforce_vault_sites,
            extra_site_urls=workflow_run_context.credential_extra_site_urls.get(key, ()),
        )

    enforced_values: set[str] = set()
    for key in parameter_keys:
        secrets = secrets_of(key)
        armed = arm(key, secrets)
        enforced_values.update(entry.secret_value for entry in armed if entry.enforced)
        if not any(entry.enforced for entry in armed):
            if refuse_siteless:
                for secret in secrets:
                    guard.arm_siteless(secret, key)
            LOG.info(
                "taskv3_credential_release_unarmed",
                parameter_key=key,
                has_tested_url=bool(workflow_run_context.credential_tested_urls.get(key)),
                observed=bool(armed),
                refused_everywhere=refuse_siteless,
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
            )
    # A value that another credential of the run holds too may also go to that one's sites. Only values already held
    # to a site are added, so this never refuses more.
    for key in run_credential_parameter_keys(task.workflow_run_id):
        if key not in parameter_keys and (shared := [value for value in secrets_of(key) if value in enforced_values]):
            arm(key, shared)
    if not guard.is_armed:
        return None
    guard.log_armed()
    return guard


def _unconsumed_otp_code(context: SkyvernContext, task_id: str) -> UnconsumedOTPCode | None:
    """The polled code an earlier plan was given but never typed, while it is still worth submitting."""
    held = context.unconsumed_otp_codes.get(task_id)
    if held is None or context.totp_codes.get(task_id) != held.value:
        return None
    if time.time() - held.obtained_at > UNCONSUMED_OTP_CODE_TTL_SECONDS:
        return None
    return held


def _release_planned_otp_code(context: SkyvernContext, task_id: str, actions: Sequence[Action]) -> None:
    """Discard the verification code the plan was given, unless the plan never typed it.

    The OTP gate can fire on a page whose code field has not rendered yet, so the plan that follows
    is a click rather than an input. Discarding the code there means the next step polls again, and
    a second poll of the same email can resolve to the sign-in link beside the code instead.
    """
    held = _unconsumed_otp_code(context, task_id)
    if held is None:
        context.pop_totp_code(task_id)
        return
    canonical = skyvern_context.strip_multi_field_totp_code_separators(held.value)
    run_context = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(context.workflow_run_id or "")
    placeholder = run_context.typed_code_placeholders.get(held.value) if run_context is not None else None
    in_parts = context.typed_codes_in_parts.get(task_id)
    for action in actions:
        if not isinstance(action, InputTextAction):
            continue
        if (
            held.value in action.text
            or (placeholder is not None and placeholder in action.text)
            or (in_parts is not None and in_parts.stand_in in action.text)
            or canonical in skyvern_context.strip_multi_field_totp_code_separators(action.text)
        ):
            context.pop_totp_code(task_id)
            return
    LOG.info(
        "Verification code was not typed by the planned actions; carrying it to the next step",
        task_id=task_id,
        code_age_seconds=round(time.time() - held.obtained_at, 1),
    )


def _first_plan_carries_consumable_totp(
    actions: list[Any],
    multi_field_source_ready: bool,
    attempt: MultiFieldTotpAttempt,
    *,
    task_id: str | None = None,
    allow_partial: bool = False,
) -> bool:
    """Whether the first plan contains a consumable action for the armed OTP group."""
    return (
        multi_field_source_ready
        and not skyvern_context.multi_field_totp_retry_budget_exhausted(task_id)
        and bool(_multi_field_totp_action_indices(actions, attempt, allow_partial=allow_partial))
    )


def _first_plan_carries_single_field_credential_totp(
    actions: list[Any],
    workflow_run_context: WorkflowRunContext | None,
    active_credential_parameter_key: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
) -> bool:
    """Recognize the single-field credential placeholder consumed by the input handler at runtime.

    ``allowed_credential_parameter_keys`` closes the SKY-15181 seam here too: the placeholder is
    resolved against the whole run context, and the active-key gate alone is exactly the stale
    cross-block key this restriction exists to ignore — so a plan whose credential is not linked
    to the originating block must fall through to the deterministic resolver, which is scoped.
    """
    if not workflow_run_context or not actions:
        return False
    if any(not isinstance(action, dict) for action in actions):
        return False
    if str(actions[0].get("action_type") or "").upper() != ActionType.INPUT_TEXT.value.upper():
        return False
    if any(
        str(action.get("action_type") or "").upper() == ActionType.INPUT_TEXT.value.upper() for action in actions[1:]
    ):
        return False
    return is_usable_credential_totp_placeholder(
        workflow_run_context,
        actions[0].get("text"),
        active_credential_parameter_key=active_credential_parameter_key,
        allowed_credential_parameter_keys=allowed_credential_parameter_keys,
    )


def _strings_under_key(value: object, key: str) -> Iterator[str]:
    if isinstance(value, dict):
        for name, item in value.items():
            if name == key and isinstance(item, str):
                yield item
            else:
                yield from _strings_under_key(item, key)
    elif isinstance(value, list):
        for item in value:
            yield from _strings_under_key(item, key)


def _task_v3_credential_totp_usable(
    workflow_run_context: WorkflowRunContext | None,
    parameters: dict[str, Any] | None,
    *,
    page_free: bool,
    block_type: str | None,
) -> bool:
    """Whether the task data holds exactly one "totp" entry, and typing it enters a code."""
    if workflow_run_context is None or page_free or block_type == BlockType.EXTRACTION:
        return False
    entries = set(_strings_under_key(parameters, "totp"))
    # Unscoped, as typing is: the block's credential scope bounds the code tools, not a typed placeholder.
    return len(entries) == 1 and is_usable_credential_totp_placeholder(
        workflow_run_context,
        entries.pop(),
        active_credential_parameter_key=None,
        allowed_credential_parameter_keys=None,
    )


def record_validation_span_attrs(span: Any, task: Task, actions: list[Action]) -> None:
    """Attach ``validation.decision`` and ``validation.reasoning_kind`` to
    ``span`` when ``task`` is a ``TaskType.validation`` step whose first parsed
    action is a ``CompleteAction`` or ``TerminateAction``.

    Exposed as a module-level helper (rather than inlined at the call site) so
    the logic is unit-testable without driving the full agent step. No-op on
    non-validation tasks or non-decisive actions — callers don't need to guard.
    """
    if task.task_type != TaskType.validation or not actions:
        return
    decision = actions[0]
    if not isinstance(decision, (CompleteAction, TerminateAction)):
        return
    validation_decision = "complete" if isinstance(decision, CompleteAction) else "terminate"
    span.set_attribute("validation.decision", validation_decision)
    span.set_attribute("validation.reasoning_kind", _classify_reasoning_kind(decision.reasoning))


def record_verification_span_attrs(span: Any, verification_thoughts: str | None) -> None:
    """Attach ``verification.reasoning_kind`` to the current
    ``skyvern.agent.complete_verify`` span based on the verifier LLM's
    ``thoughts`` field.

    Complements ``verification.status`` / ``verification.template``, which
    ``complete_verify`` already sets. Pure, module-level helper so the
    classifier logic is unit-testable without driving the full verify path.
    """
    span.set_attribute("verification.reasoning_kind", _classify_reasoning_kind(verification_thoughts))


@dataclass
class SpeculativePlan:
    scraped_page: ScrapedPage
    extract_action_prompt: str
    use_caching: bool
    llm_json_response: dict[str, Any] | None
    llm_metadata: SpeculativeLLMMetadata | None = None
    prompt_name: str = "extract-actions"


class ActionLinkedNode:
    def __init__(self, action: Action) -> None:
        self.action = action
        self.next: ActionLinkedNode | None = None


_PENDING_DISCARDED_PLAN_PERSISTS: set[asyncio.Task] = set()


async def drain_speculative_persist_tasks(context: SkyvernContext | None) -> None:
    if context is None or not context.pending_speculative_persist_tasks:
        return
    pending = context.pending_speculative_persist_tasks
    context.pending_speculative_persist_tasks = []
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True),
            timeout=SPECULATIVE_COST_PERSIST_DRAIN_TIMEOUT,
        )
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                LOG.warning("Speculative cost persistence task failed, cost may be unattributed", exc_info=result)
    except TimeoutError:
        # Bounded so a hung speculative call can't stall the run: we're back to losing
        # the cost write, which is what happened on every path before the drain existed.
        LOG.warning(
            "Speculative cost persistence did not finish before clean-up, cost may be unattributed",
            pending=len(pending),
        )


def _discard_background_task_result(task: asyncio.Task) -> None:
    # Retrieve the exception so asyncio does not warn about an unretrieved task failure.
    if not task.cancelled():
        task.exception()


async def _cancel_pending_prefetch_task(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class _BackgroundArtifactTaskTracker:
    # Instantiated fresh per agent_step call so the in-flight artifact task is isolated
    # to that call. A shared (module-global or instance) tracker would let concurrent
    # agent_step invocations await each other's background writes.
    def __init__(self) -> None:
        self.task: asyncio.Task | None = None

    async def drain(self) -> None:
        if self.task is None:
            return
        task = self.task
        self.task = None
        try:
            await task
        except Exception:
            LOG.warning("Background artifact task failed, continuing", exc_info=True)


def _build_totp_timeout_reasoning(
    task: Task, webhook_diagnostics: str | None = None, sources_checked: str | None = None
) -> str:
    # Mirror poll_otp_value's URL-then-identifier precedence so we only report the
    # source that was actually queried. URL goes through strip_query_params to keep
    # query-string tokens out of the customer-visible failure_reason.
    if not (task.totp_verification_url or task.totp_identifier):
        raise SkyvernException(
            "_build_totp_timeout_reasoning called with no TOTP source; "
            "NoTOTPVerificationCodeFound should only fire when poll_otp_value was invoked"
        )
    if task.totp_verification_url:
        polled = f"totp_verification_url={strip_query_params(task.totp_verification_url)}"
    else:
        polled = f"totp_identifier={task.totp_identifier}"
    reasoning = f"No TOTP verification code found. Going to terminate. Polled source: {polled}."
    return (
        reasoning + describe_webhook_contract_failure(webhook_diagnostics) + describe_sources_checked(sources_checked)
    )


VALIDATION_EVIDENCE_ROUTER_MODE_FLAG = "VALIDATION_EVIDENCE_ROUTER_MODE"
DEFAULT_VALIDATION_ROUTER_MIN_CONFIDENCE = 0.90


async def resolve_validation_evidence_route(
    task: Task,
    step: Step | None,
    complete_criterion: str | None,
    terminate_criterion: str | None,
    navigation_payload_str: str,
    error_code_mapping_str: str | None,
    local_datetime: str,
) -> ValidationRouterResult:
    try:
        mode_value = await app.EXPERIMENTATION_PROVIDER.get_value_cached(
            VALIDATION_EVIDENCE_ROUTER_MODE_FLAG,
            task.workflow_run_id or task.task_id,
            properties={"organization_id": task.organization_id},
        )
    except Exception:
        LOG.warning("VALIDATION_EVIDENCE_ROUTER_MODE flag read failed, defaulting to off", exc_info=True)
        mode_value = "off"

    mode_str = str(mode_value).strip().lower() if mode_value else "off"
    try:
        mode = ValidationRouterMode(mode_str)
    except ValueError:
        LOG.warning(
            "Unrecognized VALIDATION_EVIDENCE_ROUTER_MODE value; defaulting to off",
            mode_str=mode_str,
        )
        mode = ValidationRouterMode.OFF

    min_confidence = DEFAULT_VALIDATION_ROUTER_MIN_CONFIDENCE

    return await route_validation_evidence(
        complete_criterion=complete_criterion,
        terminate_criterion=terminate_criterion,
        navigation_payload_str=navigation_payload_str,
        error_code_mapping_str=error_code_mapping_str,
        local_datetime=local_datetime,
        mode=mode,
        min_confidence=min_confidence,
        llm_handler=get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER),
        step=step,
    )


class ReplacedOTPPlan(NamedTuple):
    """An authoritative OTP plan, including a deliberately empty action list."""

    json_response: dict[str, Any]
    actions: list[Action]


@dataclass(frozen=True)
class PromptBuildResult:
    prompt: str
    use_caching: bool
    prompt_name: str
    without_page_information: bool


@dataclass(frozen=True)
class StepPromptResult:
    scraped_page: ScrapedPage
    extract_action_prompt: str
    use_caching: bool
    prompt_name: str
    without_page_information: bool


async def _read_task_v3_llm_name_override(
    task_id: str, organization_id: str, workflow_permanent_id: str | None
) -> str | None:
    """Return the registered llm_key named by the TASK_V3_LLM_NAME PostHog flag, or None.

    The multivariate value is validated against the registry per task. An unset, invalid, or
    unregistered value returns None so the caller falls back to the configured model.
    """
    try:
        variant = await app.EXPERIMENTATION_PROVIDER.get_value_cached(
            "TASK_V3_LLM_NAME",
            task_id,
            properties={
                "organization_id": organization_id,
                "workflow_permanent_id": workflow_permanent_id or "not_workflow",
            },
        )
    except Exception:
        LOG.warning("Failed to read TASK_V3_LLM_NAME; using configured v3 model", exc_info=True)
        return None
    if not isinstance(variant, str) or not variant:
        return None
    # get_config synthesizes a config for unknown keys, so require an explicitly registered,
    # non-custom (not org-owned BYO) llm_key.
    if is_custom_llm_key(variant) or not LLMConfigRegistry.is_registered(variant):
        LOG.warning("TASK_V3_LLM_NAME is not a usable registered llm_key; ignoring", variant=variant)
        return None
    return variant


async def _resolve_task_v3_llm_key(task: Task) -> tuple[str, RunArm | None]:
    """Resolve Task V3's LLM key and the route arm applied to it; explicit keys keep their model and no arm."""
    if chosen_key := task.llm_key or run_us_only_llm_key():
        return LLMAPIHandlerFactory.us_only_key_for_run(chosen_key), None
    # get_task builds Task without workflow_permanent_id; the run context is the reliable source.
    context = skyvern_context.current()
    workflow_permanent_id = task.workflow_permanent_id or (context.workflow_permanent_id if context else None)
    override = await _read_task_v3_llm_name_override(task.task_id, task.organization_id, workflow_permanent_id)
    resolved = override or settings.TASK_V3_LLM_KEY or settings.LLM_KEY
    treatment_key = app.AGENT_FUNCTION.get_task_v3_llm_route_treatment_key(resolved)
    route_arm: RunArm | None = None
    if context is not None and treatment_key:
        # The arm is pinned per run, not the model: a later block with its own unpaired override keeps that key.
        arm = await resolve_run_arm(
            context,
            LLM_ROUTE_FLAG,
            distinct_id=task.workflow_run_id or task.task_id,
            organization_id=task.organization_id,
            forced=False,
        )
        if arm == "treatment":
            resolved = treatment_key
        if arm != "unrandomized":
            route_arm = arm
    return LLMAPIHandlerFactory.resolve_non_flex_llm_key_for_manual_run(resolved) or resolved, route_arm


def _goal_judge_key_skip_reason(judge_key: str | None) -> str | None:
    """Why ``judge_key`` cannot run the judge, or None: it must be a registered, non-BYO vision key."""
    if not judge_key:
        return "no_judge_model"
    if is_custom_llm_key(judge_key):
        return "judge_key_byo"
    if not LLMConfigRegistry.is_registered(judge_key):
        return "judge_key_unregistered"
    try:
        supports_vision = LLMConfigRegistry.get_config(judge_key).supports_vision
    except Exception:
        # Registered but unusable (e.g. its provider's environment is missing).
        return "judge_key_unregistered"
    if not supports_vision:
        return "judge_model_no_vision"
    return None


def _task_v3_run_secret_values(task: Task) -> set[str]:
    return (
        app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(task.workflow_run_id)
        if app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(task.workflow_run_id)
        else app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts()
    )


def _redacted_user_defined_errors(task: Task, errors: list[UserDefinedError]) -> list[dict[str, Any]]:
    """Serialize errors for the appending ``tasks.errors`` column, scrubbing run secrets first.

    The codes come from a page read, so a redacted input does not make the output safe: a secret
    typed into the form can come back in the reasoning, and this column leaves over the customer
    webhook.
    """
    run_secrets = _task_v3_run_secret_values(task)
    if not run_secrets:
        return [error.model_dump() for error in errors]
    return [
        error.model_copy(
            update={
                # model_copy skips the reasoning field validator, and redaction can LENGTHEN the
                # string, so re-apply the model's own bound rather than trusting what went in.
                "reasoning": redact_secrets_from_text(error.reasoning, run_secrets)[:ERROR_CODE_REASONING_MAX_LENGTH]
            }
        ).model_dump()
        for error in errors
    ]


def _action_block_action_succeeded(step: Step) -> bool:
    """Whether the step executed actions and each actually succeeded.

    A tolerated ``ActionFailure`` (``stop_execution_on_failure=False``, e.g. an element id the model
    picked that is not on the page) still persists the step as completed, so the step's status alone
    cannot tell a performed action from a skipped one.
    """
    actions_and_results = step.output.actions_and_results if step.output else None
    if not actions_and_results:
        return False
    return all(
        results and results[-1].success and action.status != ActionStatus.skipped
        for action, results in actions_and_results
    )


def _is_transient_page_read_refusal(exc: BaseException) -> bool:
    """Whether a browser refused a read because the page closed, is mid-navigation, or lost the
    document's context. Matched on the message across every driver family the image can hold,
    because these refusals arrive carrying more than one of those identities.
    """
    if not (is_driver_error(exc) or is_any_engine_error(exc)):
        return False
    message = str(exc)
    return (
        is_target_closed_message(message) or is_content_navigating_message(message) or is_context_lost_message(message)
    )


_BLOCK_END_DOM_TIMEOUT_SECONDS = 5.0


async def _read_page_html(browser_state: BrowserState) -> str | None:
    # v1's html_scrape content. Callers cap it: the page lookup can wait on a lost-page recovery, and get_content's
    # own timeout is 300 s.
    page = await browser_state.get_working_page(prune_excess_pages=False)
    if page is None:
        return None
    return await SkyvernFrame(frame=page, engine_selection=browser_state.engine_selection).get_content()


async def _save_block_end_dom(browser_state: BrowserState, step: Step, task_id: str) -> None:
    # Once per block after the loop.
    started = time.monotonic()
    html: str | None = None
    reason = "no_working_page"
    try:
        async with asyncio.timeout(_BLOCK_END_DOM_TIMEOUT_SECONDS):
            html = await _read_page_html(browser_state)
    except Exception as exc:
        reason = type(exc).__name__
    if html is None:
        LOG.info(
            "taskv3 block-end DOM skipped",
            task_id=task_id,
            reason=reason,
            capture_seconds=round(time.monotonic() - started, 3),
        )
        return
    with contained_effect("task_v3 block-end DOM", task_id=task_id):
        data = html.encode("utf-8")
        app.ARTIFACT_MANAGER.accumulate_action_html_to_archive(step=step, html_action=data)
        LOG.info(
            "taskv3 block-end DOM captured",
            task_id=task_id,
            bytes=len(data),
            capture_seconds=round(time.monotonic() - started, 3),
        )


async def _settle_before_post_action_screenshot(browser_state: BrowserState) -> None:
    # Never raises: `safe_wait_for_animation_end` swallows its own timeout, and a page or frame this
    # cannot reach is one the capture that follows has to handle anyway.
    try:
        page = await browser_state.get_working_page(prune_excess_pages=False)
        if page is None:
            return
        skyvern_frame = await SkyvernFrame.create_instance(
            frame=page,
            engine_selection=browser_state.engine_selection,
        )
        await skyvern_frame.safe_wait_for_animation_end(caller="taskv3_post_action_artifact")
    except Exception:
        LOG.debug("task_v3 could not settle the page before the post-action screenshot", exc_info=True)


@dataclass
class _V3ScreenshotPaintState:
    remaining_seconds: float
    timed_out_documents: dict[Page, str] = field(default_factory=dict)


async def _take_v3_post_action_screenshot(
    browser_state: BrowserState,
    state: _V3ScreenshotPaintState,
    only_page: Page | None = None,
    fields: Sequence[FilledField] = (),
) -> bytes:
    await _settle_before_post_action_screenshot(browser_state)

    async def probe() -> tuple[Page | None, str | None, bool | None]:
        if state.remaining_seconds <= 0:
            return None, None, None
        page: Page | None = None
        started = time.monotonic()
        try:
            async with asyncio.timeout(min(_V3_SCREENSHOT_PAINT_PROBE_TIMEOUT_SECONDS, state.remaining_seconds)):
                page = await browser_state.get_working_page(prune_excess_pages=False)
                # shortcut: empty containers with a visible box can look painted; upgrade to pixel checks if needed.
                if page is not None:
                    document_id, painted = await page.evaluate(PAGE_PAINTED_JS)
                    if painted:
                        state.timed_out_documents.pop(page, None)
                    return page, document_id, painted
        except Exception as exc:
            LOG.debug("task_v3 could not check post-action paint", exc_info=True)
            if isinstance(exc, TimeoutError) or _is_transient_page_read_refusal(exc):
                return page, None, False
        finally:
            state.remaining_seconds = max(0.0, state.remaining_seconds - (time.monotonic() - started))
        return page, None, None

    budget_before_probes = state.remaining_seconds
    before_page, before_document, before_painted = await probe()
    screenshot = await take_picture_of_fields(browser_state, fields, only_page)
    page, document_id, painted = await probe()
    probe_seconds = budget_before_probes - state.remaining_seconds
    document_changed = (
        before_document is not None
        and document_id is not None
        and (before_page is not page or before_document != document_id)
    )
    unpainted = before_painted is False or painted is False or document_changed
    # shortcut: a timed-out document waits again only after paint, upgrade if same-document transitions need retries.
    if (
        not unpainted
        or state.remaining_seconds <= 0
        or (page is not None and document_id is not None and state.timed_out_documents.get(page) == document_id)
    ):
        return screenshot

    wait_started = time.monotonic()
    outcome = "painted"
    try:
        async with asyncio.timeout(min(_V3_SCREENSHOT_PAINT_TIMEOUT_SECONDS, state.remaining_seconds)):
            while True:
                try:
                    page = await browser_state.get_working_page(prune_excess_pages=False)
                    if page is not None:
                        document_id, painted = await page.evaluate(PAGE_PAINTED_JS)
                        if painted:
                            state.timed_out_documents.pop(page, None)
                            break
                except Exception as exc:
                    if not _is_transient_page_read_refusal(exc):
                        raise
                await asyncio.sleep(0.2)
    except TimeoutError:
        outcome = "timeout"
        if page is not None and document_id is not None:
            state.timed_out_documents[page] = document_id
    except Exception:
        outcome = "error"
        LOG.debug("task_v3 could not wait for post-action paint", exc_info=True)
    wait_seconds = time.monotonic() - wait_started
    state.remaining_seconds = max(0.0, state.remaining_seconds - wait_seconds)

    retry_seconds = 0.0
    if outcome == "painted" and state.remaining_seconds > 0:
        retry_started = time.monotonic()
        try:
            async with asyncio.timeout(min(_V3_SCREENSHOT_PAINT_TIMEOUT_SECONDS, state.remaining_seconds)):
                screenshot = await take_picture_of_fields(browser_state, fields, only_page)
        except Exception:
            outcome = "retry_failed"
            LOG.debug("task_v3 could not recapture post-action screenshot", exc_info=True)
        finally:
            retry_seconds = time.monotonic() - retry_started
            state.remaining_seconds = max(0.0, state.remaining_seconds - retry_seconds)
    elif outcome == "painted":
        outcome = "budget_exhausted"
    LOG.info(
        "taskv3 post-action screenshot paint retry",
        outcome=outcome,
        probe_seconds=round(probe_seconds, 3),
        wait_seconds=round(wait_seconds, 3),
        retry_seconds=round(retry_seconds, 3),
        budget_remaining_seconds=round(state.remaining_seconds, 3),
    )
    return screenshot


async def _v3_earlier_tab_url(
    browser_state: BrowserState,
    task: Task,
    task_block: BaseTaskBlock | None,
    *,
    page_free: bool,
    workflow_owned_recovery: bool,
) -> str | None:
    """The address of the newest earlier tab that holds a page, when a block, or a code block's AI fallback, without a URL
    starts on an empty tab."""
    if task_block is None:
        if task.url or not workflow_owned_recovery:
            return None
    elif task_block.url or task_block._allow_blank_start:
        return None
    with contained_effect("task_v3 blank start check", task_id=task.task_id):
        page = await browser_state.get_working_page(prune_excess_pages=False)
        if page is None or not await tab_shows_nothing(page):
            return None
        tabs = await browser_state.list_valid_pages(max_pages=0)
        LOG.info(
            "task_v3 block starts on an empty tab",
            task_id=task.task_id,
            workflow_run_id=task.workflow_run_id,
            block_type=task_block.block_type if task_block is not None else None,
            other_open_tabs=sum(tab is not page for tab in tabs),
        )
        if page_free or not tabs or tabs[-1] is not page:
            return None
        for tab in reversed(tabs[:-1]):
            if page_is_http_survivor(tab) or (page_is_dead_blank(tab) and await tab_shows_nothing(tab) is False):
                return tab.url
    return None


async def _save_v3_start_screenshot(
    browser_state: BrowserState, step: Step, task_id: str, action_places: ActionPlaces | None = None
) -> None:
    # The loop captures only after actions, so this is the only image of the page before the model acts.
    # Its own paint budget, so a slow first paint cannot starve the post-action captures of theirs.
    paint_state = _V3ScreenshotPaintState(remaining_seconds=_V3_SCREENSHOT_PAINT_RUN_BUDGET_SECONDS)
    started = time.monotonic()
    try:
        async with asyncio.timeout(_V3_START_SCREENSHOT_TIMEOUT_SECONDS):
            page = await browser_state.get_working_page(prune_excess_pages=False)
            if page is None or await tab_shows_nothing(page) is not False:
                LOG.info(
                    "task_v3 start-page screenshot skipped",
                    task_id=task_id,
                    reason="no_page" if page is None else "blank_page",
                )
                return
            screenshot = await _take_v3_post_action_screenshot(browser_state, paint_state, only_page=page)
        artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
            step=step, artifact_type=ArtifactType.SCREENSHOT_ACTION, data=screenshot
        )
        if action_places is not None:
            action_places.picture_stored(screenshot, artifact_id)
        LOG.info(
            "task_v3 start-page screenshot saved",
            task_id=task_id,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
    except Exception:
        LOG.warning(
            "task_v3 failed to capture start-page screenshot",
            task_id=task_id,
            duration_ms=round((time.monotonic() - started) * 1000),
            exc_info=True,
        )


def _task_v3_goal_check_redactor(task: Task, context: SkyvernContext | None) -> Callable[[str], str]:
    """One secret set per goal check, built when the check starts."""
    # Raw runtime values too, not only the artifact-redaction set: a verification code the run read
    # back is in the trail whatever the run's masking settings are.
    secrets = _task_v3_run_secret_values(task) | (set(context.runtime_secret_values) if context else set())
    placeholder_ids = app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(task.workflow_run_id)

    def _redact(text: str) -> str:
        return redact_secrets_from_text(text, secrets, placeholder_ids=placeholder_ids, match_after_escapes=True)

    return _redact


def _build_task_v3_goal_judge(
    *,
    judge_key: str,
    task: Task,
    step: Step,
    browser_state: BrowserState,
    peek_page: Callable[[], Awaitable[Any]],
    prompt_name: str = GOAL_CHECK_PROMPT_NAME,
) -> GoalJudge:
    handler = LLMAPIHandlerFactory.get_llm_api_handler(judge_key)

    async def _goal_judge(prompt: str) -> dict[str, Any] | None:
        try:
            # The peek accessor, like the settle probe: a lost page is no evidence, and recovering it
            # at finish time could navigate.
            peek = await peek_page()
            if peek is None:
                return None
            shot = await SkyvernFrame.take_scrolling_screenshot(
                page=peek,
                mode=ScreenshotMode.LITE,
                scrolling_number=0,
                engine_selection=browser_state.engine_selection,
            )
        except Exception:
            LOG.warning(
                "taskv3 goal check screenshot failed", task_id=task.task_id, prompt_name=prompt_name, exc_info=True
            )
            return None
        response = await handler(
            prompt=prompt,
            prompt_name=prompt_name,
            step=step,
            screenshots=[shot],
        )
        return response if isinstance(response, dict) else None

    return _goal_judge


def _redact_extracted_information(value: Any, secret_values: set[str]) -> Any:
    """Scrub registered secrets from a (possibly deeply nested) extraction result.

    Iterative by design: an extraction can nest arbitrarily deep, and Python's call-stack recursion
    limit is a few hundred to a thousand frames. String and dict-key matching is boundary-anchored
    at every secret length (unlike the free-text log/HAR redaction path), since a short secret here
    can legitimately be a substring of an unrelated longer value in structured customer data.
    """

    def redact_str(text: str) -> str:
        return redact_secrets_from_text(text, secret_values, boundary_all_lengths=True)

    if isinstance(value, str):
        return redact_str(value)
    if isinstance(value, dict):
        root: Any = {}
    elif isinstance(value, list):
        root = []
    else:
        return value

    stack: list[tuple[Any, Any]] = [(value, root)]
    while stack:
        source, target = stack.pop()
        if isinstance(source, dict):
            for key, item in source.items():
                redacted_key = redact_str(key) if isinstance(key, str) else key
                # Distinct secret keys all redact to the same placeholder; suffix on collision
                # (in source insertion order) so no entry is silently overwritten.
                if isinstance(redacted_key, str) and redacted_key in target:
                    suffix = 2
                    while f"{redacted_key}#{suffix}" in target:
                        suffix += 1
                    redacted_key = f"{redacted_key}#{suffix}"
                if isinstance(item, str):
                    target[redacted_key] = redact_str(item)
                elif isinstance(item, dict):
                    child_dict: dict[Any, Any] = {}
                    target[redacted_key] = child_dict
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list: list[Any] = []
                    target[redacted_key] = child_list
                    stack.append((item, child_list))
                else:
                    target[redacted_key] = item
        else:
            for item in source:
                if isinstance(item, str):
                    target.append(redact_str(item))
                elif isinstance(item, dict):
                    child_dict = {}
                    target.append(child_dict)
                    stack.append((item, child_dict))
                elif isinstance(item, list):
                    child_list = []
                    target.append(child_list)
                    stack.append((item, child_list))
                else:
                    target.append(item)
    return root


async def _v3_page_left_blank(
    page: Page | None,
    page_provider: Callable[[], Awaitable[Page | None]],
    should_stop: Callable[[], Awaitable[bool]],
) -> Page | None:
    """The page the tools act on if it still shows nothing after a bounded settle, else None.

    A tab opened by `window.open` reads `about:blank` until its first navigation commits, so one sample
    taken as the loop returns cannot tell a popup that is loading from a page that has no document."""
    for _ in range(_V3_BLANK_PAGE_SETTLE_POLLS):
        if page is None or await tab_shows_nothing(page) is False:
            return None
        if await should_stop():
            break
        await asyncio.sleep(_V3_BLANK_PAGE_SETTLE_POLL_SECONDS)
        page = await page_provider()
    return None if page is None or await tab_shows_nothing(page) is False else page


def _v3_task_status(
    outcome: LoopOutcome, *, completion_rejection: str | None, extraction_requested: bool
) -> tuple[TaskStatus, bool]:
    """Map a Task V3 loop verdict onto the task's terminal status.

    Returns the status and whether a promised extraction went missing, because the caller needs the
    second fact again when it builds the failure reason -- recomputing it there would be a second
    definition of the same rule.
    """
    status_map = {
        "completed": TaskStatus.completed,
        "terminated": TaskStatus.terminated,
        "canceled": TaskStatus.canceled,
    }
    task_status = status_map.get(outcome.status, TaskStatus.failed)
    if completion_rejection is not None:
        task_status = TaskStatus.failed
    # A completed run with a data-extraction goal must actually carry data. The model declaring
    # completion with no extracted_output is a failed extraction, not an empty success — report it
    # as failed rather than fabricate an empty object that reads as a successful-but-empty result.
    # An explicit empty structure ({}/[]) is a real answer and is left as completed.
    missing_extraction = (
        task_status == TaskStatus.completed and extraction_requested and outcome.extracted_output is None
    )
    if missing_extraction:
        task_status = TaskStatus.failed
    return task_status, missing_extraction


def _v3_failure_reason(
    outcome: LoopOutcome,
    *,
    task_status: TaskStatus,
    completion_rejection: str | None,
    missing_extraction: bool,
    run_secrets: Collection[str],
    verification_status: str | None = None,
    session_downloads: Sequence[SessionDownload] = (),
) -> str | None:
    if task_status in (TaskStatus.completed, TaskStatus.canceled):
        failure_reason = None
    elif completion_rejection is not None:
        failure_reason = f"task_v3 reported completion but {completion_rejection}"
    elif missing_extraction:
        failure_reason = "task_v3 reported completion but returned no extracted_output for the data-extraction goal"
    # Only the model's own give-up: a loop guard, a loop error or a spent budget ended the run for its own reason. A
    # finish the completion gate converted inside the loop is still the model's call to finish here.
    elif (
        verification_status is not None
        and outcome.guard in (None, COMPLETION_GATE_GUARD)
        and outcome.status in ("failed", "terminated")
    ):
        if lost_mailbox_provider(verification_status):
            # The agent's own words may start with the same sentence, because its tool answered with it.
            own_reason = (outcome.reason or "").removeprefix(verification_status).strip()
            failure_reason = f"{verification_status} {own_reason}".rstrip()
        else:
            failure_reason = (
                f"{outcome.reason or outcome.status} (last verification code status: {verification_status})"
            )
    else:
        failure_reason = outcome.reason or outcome.status
    if failure_reason is not None:
        for download in session_downloads:
            sentence = download.refusal or (download.unfinished_reason if download.growing else None)
            if sentence and sentence not in failure_reason:
                failure_reason = f"{failure_reason} {sentence}"
    # failure_reason is a first-class field on the task webhook payload, so the model's finish
    # text leaves the system here. Redacted where it is born rather than at the persist below
    # because the redactor matches whole registered values: the error detector and the
    # non-completed block handoff, which truncates, both pass this text onward, and either could
    # otherwise hand on a fragment that no longer matches.
    if failure_reason and run_secrets:
        failure_reason = redact_secrets_from_text(failure_reason, run_secrets)
    return failure_reason


def _v3_failure_category(
    outcome: LoopOutcome,
    *,
    task_status: TaskStatus,
    rejection_guard: str | None,
    missing_extraction: bool,
    download_cut_short: bool = False,
) -> list[dict[str, Any]] | None:
    """The one named entry for what ended a failed or terminated task: no classifier reads the reason text."""
    if task_status not in (TaskStatus.failed, TaskStatus.terminated):
        return None
    rejected = rejection_guard or (V3_EXTRACTION_MISSING_REASON_CODE if missing_extraction else None)
    if rejected is None and outcome.status == "budget_exhausted":
        return [
            {"category": FailureCategory.BUDGET_EXHAUSTED.value, "confidence_float": 1.0, "reasoning": outcome.cap_trip}
        ]
    name = rejected or outcome.guard or V3_MODEL_VERDICT_REASON_CODE
    entry: dict[str, Any] = {
        "category": V3_STOP_CATEGORIES.get(name, FailureCategory.UNKNOWN).value,
        "confidence_float": 1.0,
        "reasoning": name,
        "reason_code": name,
    }
    if name == V3_MODEL_VERDICT_REASON_CODE:
        if download_cut_short:
            # Typed evidence, which a label read from the reason text does not replace.
            entry |= {
                "reasoning": "A download this block needed ended before it was complete",
                "reason_code": DOWNLOAD_CUT_SHORT_REASON_CODE,
                "evidence_source": "reason_code",
            }
        if outcome.error_code is not None:
            entry["error_code"] = outcome.error_code
        if outcome.error_code_declined:
            entry["error_code_declined"] = True
    if outcome.cap_trip is not None and rejected is None and outcome.status != "loop_error":
        # Only the stops a tripped cap can have caused carry it; the workflow run reads it.
        entry["cap_trip"] = outcome.cap_trip
    return [entry]


_ExecuteArgs = ParamSpec("_ExecuteArgs")


def _holding_replay_candidates(
    execute: Callable[Concatenate["ForgeAgent", _ExecuteArgs], Awaitable[tuple[Step, Task]]],
) -> Callable[Concatenate["ForgeAgent", _ExecuteArgs], Awaitable[tuple[Step, Task]]]:
    """Holds a download block's replay candidates from before its download baseline through every exit, so a replay its
    start URL left in flight waits for the model's selection and no hold outlives the block."""

    @functools.wraps(execute)
    async def holding(
        agent: "ForgeAgent", /, *args: _ExecuteArgs.args, **kwargs: _ExecuteArgs.kwargs
    ) -> tuple[Step, Task]:
        task = cast(Task, kwargs["task"])
        task_block = cast(BaseTaskBlock | None, kwargs.get("task_block"))
        browser_state = cast(BrowserState, kwargs["browser_state"])
        holds = bool(task_block is not None and task_block.complete_on_download and task.workflow_run_id)
        # The context it began on: a mid-run reconnect swaps browser_state's, whose hold the run's watcher ends.
        holding_context = browser_state.browser_context if holds else None
        # Inside a block this joins its scope; alone it opens one. Either way the scope also ends the holds the run's
        # download watch begins on contexts a reconnect hands it, after the task's cleanup, never one it borrowed.
        with replay_candidate_holds(own=False):
            begin_replay_candidate_hold(holding_context)
            return await execute(agent, *args, **kwargs)

    return holding


async def _take_page_reload_request(task: Task, page: Any) -> PageReloadRequest | Literal[False] | None:
    """None means no recovery is pending, False withholds it. The caller reloads only while the request still stands."""
    context = skyvern_context.current()
    if context is not None and (request := context.page_reload_request) is not None and request.pin() is not page:
        context.page_reload_request = None
    if context is None or context.page_reload_request is None:
        prepared = await app.AGENT_FUNCTION.settle_page_reload_signal(task=task)
        if prepared is not True:
            return prepared
    request = context.page_reload_request if context is not None else None
    if context is None or request is None or request.pin() is not page:
        return False
    context.page_reload_request = None
    return request


async def _recover_page(browser_state: BrowserState, task: Task, page: Any) -> bool | None:
    request = await _take_page_reload_request(task, page)
    if request is None or request is False:
        return request
    try:
        preflight_action(ReloadPageAction(task_id=task.task_id), page, site="internal_refresh")
        return await browser_state.reload_page(page=page, still_wanted=request.still_wanted)
    except Exception:
        skyvern_context.ensure_context().page_reload_request = request
        raise


async def _recover_page_action(
    browser_state: BrowserState, task: Task, page: Any, action: ReloadPageAction
) -> bool | None:
    recovered: bool | None = False
    action.started_at = naive_utc_now()
    try:
        recovered = await _recover_page(browser_state, task, page)
        return recovered
    finally:
        if recovered is not None:
            with contained_effect("persist page recovery action"):
                action.finished_at = naive_utc_now()
                action.status = ActionStatus.completed if recovered else ActionStatus.failed
                action.action_id = (await app.DATABASE.workflow_params.create_action(action=action)).action_id


def _is_computer_use_task(task: Task, *, when_unknown: bool = False) -> bool:
    # The step's engine lives on the run context; only execute_step sets it, for the task it is running.
    context = skyvern_context.current()
    if context is None or context.task_id != task.task_id:
        return when_unknown
    return context.engine in CUA_ENGINES and not context.computer_use_on_page


async def _computer_surface(task: Task) -> ComputerSurface | None:
    """The desktop a computer-use step acts on; None sends it to the page, as a browser block's always is."""
    # Asked either way: the hook refuses a run whose machine is not bound in this process.
    surface = await app.AGENT_FUNCTION.get_computer_surface(task)
    context = skyvern_context.current()
    on_page = context is not None and context.task_id == task.task_id and context.computer_use_on_page
    return None if on_page else surface


class ForgeAgent:
    def __init__(self) -> None:
        self.async_operation_pool = AsyncOperationPool()

    async def _keep_cell_download(
        self,
        task: Task,
        artifact: Artifact,
        source_name: str,
        *,
        run_dir: Path,
        taken_names: set[str],
        download_suffix: str | None,
        randomize_if_missing: bool,
        validate_claimed_type: bool,
    ) -> Path | PayloadRejection | None:
        """The run's own named copy of a registered cell download; None when it cannot be credited to the task."""
        async with verified_cell_download(run_dir, artifact, app.STORAGE.retrieve_artifact_to_path) as verified:
            if verified is None:
                return None
            if (
                verified.is_copy
                and artifact.task_id == task.task_id
                and verified.path.name == artifact.download_filename
                and not validate_claimed_type
            ):
                return verified.path
            if validate_claimed_type:
                rejection = await asyncio.to_thread(claimed_type_rejection, verified.path, source_name)
                if rejection is not None:
                    return rejection
            extension = real_download_extension(source_name, verified.path)
            if download_suffix:
                filename = download_filename_from_suffix(
                    download_suffix, extension, taken_names, original_filename=source_name
                )
            elif randomize_if_missing:
                file_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
                filename = f"download-{datetime.now().strftime('%Y%m%d%H%M%S%f')}-{file_id}"
                filename = unique_download_filename(filename, extension, taken_names)
            else:
                filename = unique_download_filename(source_name, Path(source_name).suffix or extension, taken_names)
            stored_name = await app.DATABASE.artifacts.name_observed_session_download(
                artifact, filename=filename, task_id=task.task_id
            )
            if stored_name is None:
                return None
            if verified.is_copy and verified.path.name == stored_name:
                return verified.path
            return publish_cell_download_copy(run_dir, artifact.artifact_id, stored_name, verified.path)

    async def _finalize_downloaded_files_for_task(
        self,
        task: Task,
        *,
        organization_id: str,
        download_suffix: str | None,
        list_files_before: list[str],
        randomize_if_missing: bool,
        attempt_started_at: datetime | None = None,
        recorded_into: list[str] | None = None,
        materialized_sources: dict[str, str] | None = None,
        rejected_into: list[str] | None = None,
        validate_claimed_type: bool = True,
    ) -> list[str]:
        """Rename newly downloaded files for a task before persistence.

        Returns new pre-rename paths and confirmed cell download URIs. ``recorded_into``
        receives local output paths, including private copies of registered cell downloads.
        """
        if not task.workflow_run_id:
            return []

        context = skyvern_context.current()
        download_run_id = resolve_run_download_id(context, fallback_run_id=task.workflow_run_id) or task.workflow_run_id
        workflow_download_directory = get_path_for_workflow_download_directory(download_run_id)
        await wait_for_pending_renames(workflow_download_directory)
        list_files_after = list_files_in_directory(workflow_download_directory, attempt_started_at=attempt_started_at)
        registered_cell_downloads: dict[str, Artifact] = {}
        if task.browser_session_id:
            session_files, registered_cell_downloads = await scope_session_downloads(
                organization_id=organization_id,
                browser_session_id=task.browser_session_id,
                run_id=download_run_id,
                attempt_started_at=attempt_started_at,
                storage=app.STORAGE,
            )
            list_files_after += session_files

        files_to_rename = [
            file
            for file in new_downloads(list_files_after, list_files_before)
            if Path(file).suffix != BROWSER_DOWNLOADING_SUFFIX
        ]
        if not files_to_rename:
            return []

        def record_rejection(file: str, claimed_filename: str, rejection: PayloadRejection) -> None:
            LOG.warning(
                "Rejected downloaded file whose content contradicts its claimed type",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                reason=rejection.reason,
                size=rejection.size,
                sniffed_type=rejection.sniffed_type,
            )
            if context is not None:
                context.record_download_failure(
                    task.task_id,
                    rejected_download_reason(rejection.sniffed_type, claimed_filename),
                )
            if rejected_into is not None:
                rejected_into.append(file)

        if validate_claimed_type:
            valid_files_to_rename = []
            for file in files_to_rename:
                if file.startswith(("s3://", "gs://")):
                    valid_files_to_rename.append(file)
                    continue
                file_path = Path(workflow_download_directory, file)
                if not file_path.exists():
                    valid_files_to_rename.append(file)
                    continue
                original_filename = (
                    context.download_suffix_applied_files.get(file_path.name, (file_path.name, ""))[0]
                    if context
                    else file_path.name
                )

                try:
                    rejection = await asyncio.to_thread(claimed_type_rejection, file_path, original_filename)
                except FileNotFoundError:
                    continue
                if rejection is None:
                    valid_files_to_rename.append(file)
                    continue
                record_rejection(file, original_filename, rejection)
                file_path.unlink(missing_ok=True)
            files_to_rename = valid_files_to_rename
        # A persistent-session download lands in the session dir and, for blob: URLs, is also written to
        # the run dir by the eager carve-out; dedupe the session copy by content so FileUploadBlock uploads
        # one file, not two (SKY-14276). Seed the snapshot only from local paths newly discovered for this
        # task (the eager carve-out copies) — never from baseline files already present before the task, or
        # a new session download that happens to share bytes with a baseline would be wrongly dropped. With
        # no s3://, gs:// candidate nothing consults the snapshot, so no local file is hashed either.
        run_dir_checksums: set[str] = set()
        if any(
            file.startswith(("s3://", "gs://")) and file not in registered_cell_downloads for file in files_to_rename
        ):
            for local_file in files_to_rename:
                if local_file.startswith(("s3://", "gs://")):
                    continue
                try:
                    run_dir_checksums.add(calculate_sha256_for_file(local_file))
                except OSError:
                    # A listed file that can't be read (vanished mid-finalization, permissions) just
                    # doesn't participate in dedupe — fail open toward materializing, never toward dropping.
                    continue
        rejected_session_downloads: set[str] = set()
        uncredited_session_downloads: set[str] = set()
        cell_copy_names: set[str] | None = None
        for file in files_to_rename:
            cell_artifact = registered_cell_downloads.get(file)
            source_name = Path(file).name
            original_filename = (
                context.download_suffix_applied_files.get(source_name, (source_name, ""))[0] if context else source_name
            )
            if cell_artifact is not None:
                if cell_artifact.task_id not in (None, task.task_id) or not is_download_timestamp_current(
                    cell_artifact.created_at, task.created_at
                ):
                    uncredited_session_downloads.add(file)
                    continue
                if cell_copy_names is None:
                    cell_copy_names = {Path(path).name for path in list_files_in_directory(workflow_download_directory)}
                    cell_copy_names.update(
                        path.name for path in (workflow_download_directory / CELL_DOWNLOAD_COPIES).glob("*/*")
                    )
                kept = await self._keep_cell_download(
                    task,
                    cell_artifact,
                    source_name,
                    run_dir=workflow_download_directory,
                    taken_names=cell_copy_names,
                    download_suffix=download_suffix,
                    randomize_if_missing=randomize_if_missing,
                    validate_claimed_type=validate_claimed_type,
                )
                if isinstance(kept, PayloadRejection):
                    record_rejection(file, source_name, kept)
                    rejected_session_downloads.add(file)
                elif kept is None:
                    uncredited_session_downloads.add(file)
                else:
                    cell_copy_names.add(kept.name)
                    if recorded_into is not None:
                        recorded_into.append(str(kept))
                continue
            local_file_name = file
            if file.startswith(("s3://", "gs://")):
                if file.startswith("s3://"):
                    file_data = await get_aws_client().download_file(file, log_exception=False)
                else:
                    file_data = await get_gcs_client().download_file(file, log_exception=False)
                if file_data is None:
                    if validate_claimed_type:
                        uncredited_session_downloads.add(file)
                    continue
                if not file_data and not validate_claimed_type:
                    continue
                local_file_name = file.split("/")[-1]
                if validate_claimed_type:
                    rejection_reason = _payload_contradiction_reason(
                        file_data, "", original_filename, allow_typed_extensionless_html=True
                    )
                    if rejection_reason is not None:
                        record_rejection(
                            file,
                            original_filename,
                            PayloadRejection(rejection_reason, len(file_data), _sniff_payload_type(file_data)),
                        )
                        rejected_session_downloads.add(file)
                        continue
                candidate_checksum = hashlib.sha256(file_data).hexdigest()
                if candidate_checksum in run_dir_checksums:
                    continue
                run_dir_checksums.add(candidate_checksum)
                held_path = Path(workflow_download_directory, local_file_name)
                # An earlier step keeps its file: this one may share it only with equal bytes and no rename to follow.
                if held_path.is_file() and (
                    (str(held_path) in list_files_before and (download_suffix or randomize_if_missing))
                    or calculate_sha256_for_file(str(held_path)) != candidate_checksum
                ):
                    held_names = {Path(path).name for path in list_files_in_directory(workflow_download_directory)}
                    local_file_name = unique_download_filename(local_file_name, held_path.suffix, held_names)
                with open(os.path.join(workflow_download_directory, local_file_name), "wb") as f:
                    f.write(file_data)

            local_basename = Path(local_file_name).name
            if Path(local_basename).suffix == BROWSER_DOWNLOADING_SUFFIX:
                LOG.warning(
                    "Detecting incompleted download file, skip the rename",
                    file=local_file_name,
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                )
                continue

            file_extension = real_download_extension(
                original_filename, os.path.join(workflow_download_directory, local_file_name)
            )

            if download_suffix:
                # local_file_name is a bare basename for session (s3/gs) files but an absolute path for
                # run-dir files; compare on basenames so a file already named by download_suffix is not
                # treated as its own collision and bumped to ``<name>_1``.
                existing_names = {
                    Path(f).name
                    for f in list_files_in_directory(workflow_download_directory)
                    if Path(f).name != local_basename
                }
                desired_name = download_filename_from_suffix(
                    download_suffix,
                    file_extension,
                    existing_names,
                    original_filename=original_filename,
                )
                # finalize_* keys avoid the forge_log processor, which overwrites bare task_id/
                # workflow_run_id with the ambient context's values; under a stale/shared context those
                # would otherwise mask the task actually being finalized (the divergence to diagnose).
                LOG.info(
                    "download_suffix_finalize_rename",
                    execution_path="agent_finalize",
                    finalize_task_id=task.task_id,
                    finalize_workflow_run_id=task.workflow_run_id,
                    context_task_id=context.task_id if context else None,
                    pre_rename_filename_fp=diagnostic_fingerprint(local_basename),
                    passed_download_suffix_fp=diagnostic_fingerprint(download_suffix),
                    context_download_suffix_fp=diagnostic_fingerprint(context.download_suffix if context else None),
                    desired_name_fp=diagnostic_fingerprint(desired_name),
                    will_rename=local_basename != desired_name,
                )
                recorded_path = os.path.join(workflow_download_directory, local_file_name)
                unnamed_path = recorded_path
                if local_basename != desired_name:
                    recorded_path = rename_file(recorded_path, desired_name)
                # rename_file returns the old path when it fails, so that file gets no receipt.
                if context is not None and (recorded_path != unnamed_path or local_basename == desired_name):
                    await context.record_configured_download(recorded_path, download_run_id)
                if recorded_into is not None:
                    recorded_into.append(recorded_path)
                if materialized_sources is not None and recorded_path != file:
                    materialized_sources[recorded_path] = file
                continue

            if randomize_if_missing:
                random_file_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
                final_file_name = f"download-{datetime.now().strftime('%Y%m%d%H%M%S%f')}-{random_file_id}"
            else:
                if recorded_into is not None:
                    recorded_into.append(os.path.join(workflow_download_directory, local_file_name))
                continue

            base_final_file_name = final_file_name
            target_path = os.path.join(workflow_download_directory, final_file_name + file_extension)
            counter = 1
            while os.path.exists(target_path):
                final_file_name = f"{base_final_file_name}_{counter}"
                target_path = os.path.join(workflow_download_directory, final_file_name + file_extension)
                counter += 1

            recorded_path = rename_file(
                os.path.join(workflow_download_directory, local_file_name),
                final_file_name + file_extension,
            )
            if recorded_into is not None:
                recorded_into.append(recorded_path)

        return [
            file
            for file in files_to_rename
            if file not in rejected_session_downloads and file not in uncredited_session_downloads
        ]

    async def _close_claimed_download_popups(
        self,
        task: Task,
        browser_state: BrowserState | None,
        claims: list[Page],
        late_candidates: list[Page] | None = None,
    ) -> None:
        """Close exact owned pages in the current BrowserContext after durable download credit.

        Action claims and context-listener candidates share one deadline and close regardless of URL,
        commit state, content, or scraper visibility.
        """
        owned_pages = list(claims)
        for candidate in late_candidates or []:
            if all(candidate is not owned for owned in owned_pages):
                owned_pages.append(candidate)
        if not owned_pages:
            return
        total = len(owned_pages)
        if browser_state is None:
            LOG.info(
                "Skipping credited download popup close: no browser state",
                task_id=task.task_id,
                claims_taken=total,
                skip_reason="no_browser_state",
            )
            return
        try:
            owning_context = browser_state.browser_context
        except Exception:
            # A context-access fault (e.g. a torn-down/recycled session) must not overturn the durable
            # credit. Claims were already atomically taken, so simply expire them without a close. Log
            # only a bounded reason — never an exception payload.
            LOG.info(
                "Skipping credited download popup close: browser context unavailable",
                task_id=task.task_id,
                claims_taken=total,
                skip_reason="context_unavailable",
            )
            return
        closed = 0
        close_failed = 0
        skipped_already_closed = 0
        skipped_foreign_context = 0
        skipped_budget_exhausted = 0
        # One monotonic deadline shared across the whole sequential batch, so a same-context popup storm
        # cannot delay the credited-task handoff by N x BROWSER_PAGE_CLOSE_TIMEOUT: each attempted close
        # gets only the remaining budget, and once it is exhausted the rest are consumed without a close.
        batch_deadline = time.monotonic() + BROWSER_PAGE_CLOSE_TIMEOUT
        for popup in owned_pages:
            try:
                if popup.is_closed():
                    skipped_already_closed += 1
                    continue
                # A recycled/replaced context (stale claim) or a page from another context falls here
                # and is left open; only a page in the run's current BrowserContext is closable.
                if popup.context is not owning_context:
                    skipped_foreign_context += 1
                    continue
                remaining = batch_deadline - time.monotonic()
                if remaining <= 0:
                    # Budget spent by earlier closes: expire the claim without attempting a close.
                    skipped_budget_exhausted += 1
                    continue
                # Bound this close to the batch's remaining budget so one hung popup cannot stretch the
                # batch past a single BROWSER_PAGE_CLOSE_TIMEOUT.
                async with asyncio.timeout(remaining):
                    await popup.close()
                closed += 1
            except Exception:
                # Bounded, non-sensitive: a failed close never overturns durable credit and never emits
                # the exception (URL/message/repr could carry a signed download URL or page content).
                close_failed += 1
        LOG.info(
            "Closed credited download popups",
            task_id=task.task_id,
            claims_taken=total,
            closed=closed,
            close_failed=close_failed,
            skipped_already_closed=skipped_already_closed,
            skipped_foreign_context=skipped_foreign_context,
            skipped_budget_exhausted=skipped_budget_exhausted,
        )

    async def _close_credited_download_popups(self, task: Task, browser_state: BrowserState | None) -> None:
        """complete_on_download credit seam: take this task's recorded download-popup claims and close
        the popups the download action opened."""
        context = skyvern_context.current()
        if context is None:
            return
        claims = context.take_download_popup_claims(task.task_id)
        late_candidates = context.take_download_popup_late_candidates(task.task_id)
        await self._close_claimed_download_popups(task, browser_state, claims, late_candidates)

    async def _wait_for_in_flight_downloads(
        self,
        task: Task,
        task_block: BaseTaskBlock,
        organization_id: str,
        *,
        timeout_cap: float | None = None,
        attempt_started_at: datetime | None = None,
        exhausted: set[str] | None = None,
        should_cancel: Callable[[], Awaitable[bool]] | None = None,
        native_failure_quiescent: Callable[[], Awaitable[bool]] | None = None,
        session_downloads: SessionDownloadWatch | None = None,
    ) -> bool:
        """Block until any download the task already kicked off settles (or times out).

        `timeout_cap`, when given, only ever shrinks the wait to the caller's remaining budget
        (e.g. the v3 loop's deadline); `exhausted` excludes paths that already hit
        DownloadFileMaxWaitingTime once so they aren't re-awaited on every subsequent call.
        `should_cancel`, when given, is polled every second while the download wait is in flight
        (the v3 loop otherwise only polls between tool calls, which this wait can outlast) and
        cancels the wait early if it fires.

        Returns True only when `should_cancel` fired and cut the wait short; False in every other
        case (no in-flight downloads, budget already spent, normal completion, or a
        DownloadFileMaxWaitingTime timeout) so callers can tell a cancel apart from a landed file.
        """
        if timeout_cap is not None and timeout_cap <= 0:
            return False
        context = skyvern_context.current()
        workflow_download_directory = get_path_for_workflow_download_directory(
            resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
        )

        downloading_files = list_downloading_files_in_directory(
            workflow_download_directory, attempt_started_at=attempt_started_at
        )
        if task.browser_session_id:
            browser_session_downloading_files = await app.STORAGE.list_downloading_files_in_browser_session(
                organization_id=organization_id,
                browser_session_id=task.browser_session_id,
            )
            downloading_files = downloading_files + browser_session_downloading_files
        if exhausted:
            downloading_files = [path for path in downloading_files if path not in exhausted]
        if session_downloads is not None and not await session_downloads.awaited():
            session_downloads = None
        if len(downloading_files) > 0 or session_downloads is not None:
            LOG.info(
                "Detecting files are still downloading, waiting for files to be completely downloaded.",
                downloading_files=downloading_files,
            )
            timeout = task_block.download_timeout or BROWSER_DOWNLOAD_TIMEOUT
            if timeout_cap is not None:
                timeout = min(timeout, timeout_cap)
            try:
                if should_cancel is None and native_failure_quiescent is None:
                    await wait_for_download_finished(
                        downloading_files=downloading_files,
                        timeout=timeout,
                        session_downloads=session_downloads,
                    )
                else:
                    return await self._wait_for_download_finished_cancellable(
                        downloading_files=downloading_files,
                        timeout=timeout,
                        should_cancel=should_cancel,
                        native_failure_quiescent=native_failure_quiescent,
                        session_downloads=session_downloads,
                    )
            except DownloadFileMaxWaitingTime as e:
                LOG.warning(
                    "There're several long-time downloading files, these files might be broken",
                    downloading_files=e.downloading_files,
                    workflow_run_id=task.workflow_run_id,
                )
                if exhausted is not None:
                    exhausted.update(e.downloading_files)
        return False

    async def _wait_for_download_finished_cancellable(
        self,
        *,
        downloading_files: list[str],
        timeout: float,
        should_cancel: Callable[[], Awaitable[bool]] | None,
        native_failure_quiescent: Callable[[], Awaitable[bool]] | None = None,
        session_downloads: SessionDownloadWatch | None = None,
    ) -> bool:
        """Returns True when should_cancel fired and the wait was cut short; False on normal completion."""
        wait_task = asyncio.ensure_future(
            wait_for_download_finished(
                downloading_files=downloading_files, timeout=timeout, session_downloads=session_downloads
            )
        )
        native_check: asyncio.Task[bool] | None = None

        async def check_native() -> bool:
            if native_failure_quiescent is not None and await native_failure_quiescent():
                # Stop at the observation, before another poll could reuse a stale quiescent result.
                wait_task.cancel()
                return True
            return False

        try:
            # Probe at once: a retained partial from an already-failed download would otherwise cost a poll per call.
            if native_failure_quiescent is not None:
                native_check = asyncio.ensure_future(check_native())
            while True:
                done, _pending = await asyncio.wait({wait_task}, timeout=_IN_FLIGHT_DOWNLOAD_CANCEL_POLL_SECONDS)
                if wait_task in done:
                    if wait_task.cancelled() and native_check is not None and await native_check:
                        return False
                    await wait_task
                    return False
                if should_cancel is not None and await should_cancel():
                    LOG.info(
                        "Cancelling in-flight download wait: run was canceled",
                        downloading_files=downloading_files,
                    )
                    wait_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wait_task
                    return True
                if native_check is not None and native_check.done():
                    # A True probe already cancelled wait_task; re-probing could re-raise that cancellation.
                    if await native_check:
                        return False
                    native_check = None
                if native_failure_quiescent is not None and native_check is None:
                    native_check = asyncio.ensure_future(check_native())
        finally:
            pending: list[asyncio.Future[Any]] = [wait_task] if native_check is None else [wait_task, native_check]
            for pending_task in pending:
                if not pending_task.done():
                    pending_task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def create_task_and_step_from_block(
        self,
        task_block: BaseTaskBlock,
        workflow: Workflow,
        workflow_run: WorkflowRun,
        workflow_run_context: WorkflowRunContext,
        task_order: int,
        task_retry: int,
        runs_task_v3: bool,
    ) -> tuple[Task, Step]:
        task_block_parameters = task_block.parameters
        navigation_payload = {}
        for parameter in task_block_parameters:
            navigation_payload[parameter.key] = workflow_run_context.get_value(parameter.key)

        task_url = task_block.url
        # The workflow editor saves an unset URL as "". Such a block keeps it when its tab was lost, because only then
        # does the block's start reopen the tab.
        if task_url is None or (runs_task_v3 and task_order == 0 and task_url == ""):
            browser_state = app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id=workflow_run.workflow_run_id)
            if workflow_run.parent_workflow_run_id:
                browser_session_id = workflow_run_context.browser_session_id or workflow_run.browser_session_id
                if browser_state is None and not browser_session_id:
                    # Only in-memory inheritance uses the parent's cache. An attached child,
                    # including one sharing a PBS, acquires its session through the browser manager.
                    browser_state = app.BROWSER_MANAGER.get_for_workflow_run(
                        workflow_run_id=workflow_run.workflow_run_id,
                        parent_workflow_run_id=workflow_run.parent_workflow_run_id,
                    )
                elif (
                    browser_session_id and is_external_browser_state(browser_state) and not browser_state.is_connected()
                ):
                    # Leave lost attachments to block execution's existing acquisition path.
                    browser_state = None
            if browser_state is not None and (
                task_url is None or await browser_state.get_working_page(prune_excess_pages=False) is not None
            ):
                working_page = await resolve_inherited_workflow_task_page(
                    browser_state=browser_state,
                    workflow_run_id=workflow_run.workflow_run_id,
                    support_empty_page=runs_task_v3 or task_block._allow_blank_start,
                )
                task_url = working_page.url
            else:
                LOG.info("No open page found for workflow run, setting task url to empty string")
                task_url = ""

        task = await app.DATABASE.tasks.create_task(
            url=task_url,
            task_type=task_block.task_type,
            complete_criterion=task_block.complete_criterion,
            terminate_criterion=task_block.terminate_criterion,
            title=task_block.title or task_block.label,
            webhook_callback_url=None,
            totp_verification_url=task_block.totp_verification_url,
            totp_identifier=normalize_blank_totp_identifier(task_block.totp_identifier),
            navigation_goal=task_block.navigation_goal,
            data_extraction_goal=task_block.data_extraction_goal,
            navigation_payload=navigation_payload,
            organization_id=workflow_run.organization_id,
            proxy_location=workflow_run.proxy_location,
            extracted_information_schema=task_block.data_schema,
            workflow_run_id=workflow_run.workflow_run_id,
            attempt_number=workflow_run_context.attempt_number,
            order=task_order,
            retry=task_retry,
            max_steps_per_run=task_block.max_steps_per_run,
            error_code_mapping=task_block.error_code_mapping,
            workflow_system_prompt=task_block.workflow_system_prompt,
            include_action_history_in_verification=task_block.include_action_history_in_verification,
            model=task_block.model,
            max_screenshot_scrolling_times=workflow_run.max_screenshot_scrolls,
            extra_http_headers=workflow_run.extra_http_headers,
            cdp_connect_headers=workflow_run.cdp_connect_headers,
            browser_address=workflow_run.browser_address,
            browser_session_id=workflow_run.browser_session_id,
            download_timeout=task_block.download_timeout,
            include_extracted_text=task_block.include_extracted_text,
            stores_only_decision=task_block._stores_only_decision,
        )
        LOG.info(
            "Created a new task for workflow run",
            sampling=True,
            workflow_id=workflow.workflow_id,
            workflow_run_id=workflow_run.workflow_run_id,
            task_id=task.task_id,
            url=task.url,
            title=task.title,
            proxy_location=task.proxy_location,
            task_order=task_order,
            task_retry=task_retry,
        )
        if await run_lease_lost(workflow_run.workflow_run_id):
            await self.fail_child_task_after_lease_loss(task)
            raise ChildStartRefusedAfterLeaseLoss(task.task_id)
        # Update task status to running
        task = await app.DATABASE.tasks.update_task(
            task_id=task.task_id,
            organization_id=task.organization_id,
            status=TaskStatus.running,
        )

        step = await app.DATABASE.tasks.create_step(
            task.task_id,
            order=0,
            retry_index=0,
            organization_id=task.organization_id,
        )
        LOG.info(
            "Created new step for workflow run",
            sampling=True,
            workflow_id=workflow.workflow_id,
            workflow_run_id=workflow_run.workflow_run_id,
            order=step.order,
            retry_index=step.retry_index,
        )
        return task, step

    async def fail_child_task_after_lease_loss(self, task: Task) -> None:
        # Another process owns the run now, so the child this process just created must not stay open.
        try:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=task.organization_id,
                status=TaskStatus.failed,
                failure_reason=RUN_FINALIZED_ELSEWHERE_REASON,
                keep_final_status=True,
            )
        except Exception:
            LOG.warning("Failed to fail child task after run lease loss", task_id=task.task_id, exc_info=True)

    async def create_task_and_step_from_code_block(
        self,
        code_block: CodeBlock,
        organization_id: str | None,
        workflow_run_id: str,
        task_url: str,
    ) -> tuple[Task, Step]:
        """Container task v1 for a code block's recorded actions, also the seat for future agent fallback."""
        task_order, task_retry = await BaseTaskBlock.get_task_order(workflow_run_id, 0)
        task: Task | None = None
        try:
            task = await app.DATABASE.tasks.create_task(
                url=task_url,
                title=code_block.label,
                navigation_goal=code_block.prompt or None,
                data_extraction_goal=None,
                navigation_payload=None,
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                attempt_number=app.WORKFLOW_CONTEXT_MANAGER.get_attempt_number(workflow_run_id),
                order=task_order,
                retry=task_retry,
            )
            if await run_lease_lost(workflow_run_id):
                await self.fail_child_task_after_lease_loss(task)
                raise ChildStartRefusedAfterLeaseLoss(task.task_id)
            task = await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.running,
            )
            step = await app.DATABASE.tasks.create_step(
                task.task_id,
                order=0,
                retry_index=0,
                organization_id=organization_id,
            )
        except ChildStartRefusedAfterLeaseLoss:
            raise
        except Exception:
            if task is not None:
                with contextlib.suppress(Exception):
                    await app.DATABASE.tasks.update_task(
                        task_id=task.task_id,
                        organization_id=organization_id,
                        status=TaskStatus.failed,
                    )
            raise
        return task, step

    async def create_task(self, task_request: TaskRequest, organization_id: str) -> Task:
        webhook_callback_url = str(task_request.webhook_callback_url) if task_request.webhook_callback_url else None
        totp_verification_url = str(task_request.totp_verification_url) if task_request.totp_verification_url else None
        # validate browser session id
        if task_request.browser_session_id:
            browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
                session_id=task_request.browser_session_id,
                organization_id=organization_id,
            )
            if not browser_session:
                raise BrowserSessionNotFound(browser_session_id=task_request.browser_session_id)
            unusable = unusable_browser_session_error(
                browser_session, refused_at_submission=True, submission_path="task_v1"
            )
            if unusable is not None:
                raise unusable

        task = await app.DATABASE.tasks.create_task(
            url=str(task_request.url),
            title=task_request.title,
            webhook_callback_url=webhook_callback_url,
            totp_verification_url=totp_verification_url,
            totp_identifier=task_request.totp_identifier,
            otp_request_id=task_request.otp_request_id,
            navigation_goal=task_request.navigation_goal,
            complete_criterion=task_request.complete_criterion,
            terminate_criterion=task_request.terminate_criterion,
            data_extraction_goal=task_request.data_extraction_goal,
            navigation_payload=task_request.navigation_payload,
            organization_id=organization_id,
            proxy_location=task_request.proxy_location,
            extracted_information_schema=task_request.extracted_information_schema,
            error_code_mapping=task_request.error_code_mapping,
            workflow_system_prompt=task_request.workflow_system_prompt,
            application=task_request.application,
            include_action_history_in_verification=task_request.include_action_history_in_verification,
            model=task_request.model,
            max_screenshot_scrolling_times=task_request.max_screenshot_scrolls,
            extra_http_headers=task_request.extra_http_headers,
            cdp_connect_headers=task_request.cdp_connect_headers,
            browser_session_id=task_request.browser_session_id,
            requested_by=task_requester_id(organization_id),
            browser_address=task_request.browser_address,
            download_timeout=task_request.download_timeout,
            include_extracted_text=task_request.include_extracted_text,
        )
        LOG.info(
            "Created new task",
            task_id=task.task_id,
            url=task.url,
            proxy_location=task.proxy_location,
            organization_id=organization_id,
        )
        return task

    async def register_async_operations(self, organization: Organization, task: Task, page: Page) -> None:
        operations = await app.AGENT_FUNCTION.generate_async_operations(organization, task, page)
        self.async_operation_pool.add_operations(task.task_id, operations)

    async def _task_run_stopped(self, task: Task) -> bool:
        try:
            refreshed = await app.DATABASE.tasks.get_task(task_id=task.task_id, organization_id=task.organization_id)
        except Exception:
            LOG.warning("Cancel poll failed to read task", task_id=task.task_id, exc_info=True)
            refreshed = None
        if refreshed and refreshed.status in (TaskStatus.canceled, TaskStatus.timed_out):
            return True
        # A workflow task also stops when its parent run is canceled or reaped to timed_out, not
        # just the task row. Fail open on a lookup error: a DB blip must not fail a healthy run.
        if task.workflow_run_id:
            try:
                workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                    workflow_run_id=task.workflow_run_id, organization_id=task.organization_id
                )
            except Exception:
                LOG.warning("Cancel poll failed to read workflow run", task_id=task.task_id, exc_info=True)
                return False
            if workflow_run and workflow_run.status in (WorkflowRunStatus.canceled, WorkflowRunStatus.timed_out):
                return True
        return False

    @_holding_replay_candidates
    async def _execute_task_v3(
        self,
        *,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        organization: Organization,
        api_key: str | None,
        close_browser_on_completion: bool,
        browser_session_id: str | None,
        task_block: BaseTaskBlock | None = None,
        workflow_owned_recovery: bool = False,
        recovery_credential_parameter_keys: list[str] | None = None,
        recovery_release_parameter_keys: list[str] | None = None,
        recovery_enforce_vault_sites: bool = True,
        recovery_code_progress: CodeProgressRecord | None = None,
        recovery_capture_publisher: RecoveryCapturePublisher | None = None,
        start_url_download: StartUrlDownload | None = None,
        start_url_site_error: StartUrlSiteError | None = None,
        starting_page: StartingPage | None = None,
        dialogs_since: float,
    ) -> tuple[Step, Task]:
        """Run a whole task via the native Task V3 tool-loop (one persistent conversation).

        The loop owns the page for the entire task and returns a single outcome, which we
        map onto the task's terminal state here. Runs exactly once: the caller returns
        next_step=None for this engine, so neither retry nor execute-all-steps recursion fires.

        `workflow_owned_recovery` marks a run a workflow drives on its own live browser without a
        block of its own (the code block AI fallback). It gets the block treatment — the v3 step
        floor and its in-loop extension, the workflow-run ceiling, per-call page re-resolution and
        child-frame reach — except that a step limit the customer chose holds.
        """
        from skyvern.forge.sdk.api.files import get_download_dir, resolve_run_download_id
        from skyvern.forge.taskv3.auth_tools import VerificationState, build_auth_tools
        from skyvern.forge.taskv3.captcha_tools import build_captcha_tools
        from skyvern.forge.taskv3.engine import (
            DEFAULT_DEADLINE_SECONDS,
            MAX_TOKENS_CEILING,
            MIN_ACTION_STEPS,
            coerce_v3_parameters,
            run_task_v3_agent_loop,
            taskv3_runaway_backstops,
        )
        from skyvern.forge.taskv3.goal_composition import (
            GoalDirectives,
            compose_goal,
            customer_texts,
            goal_sources,
            present_page_derived,
            render_block_context,
        )
        from skyvern.forge.taskv3.handoff_redaction import (
            MAX_PERSISTED_FINISH_REASON_CHARS,
            mask_signed_urls_in_text,
            sanitize_handoff_url,
        )
        from skyvern.forge.taskv3.opaque_refs import mask_opaque_urls
        from skyvern.forge.taskv3.tools import (
            NO_ONE_TIME_CODE_SOURCE,
            _observable_child_frames,
            _recorded_work_frames,
            downloaded_line,
            pending_marker,
            read_download_head,
            reading_passively,
            untold_session_downloads,
        )

        # Every task re-resolves the live working page on every tool call, so a click that opens a
        # new tab/popup is followed (mirrors the step engine's get_working_page re-fetch).
        # Fail fast (with the recovery attempt must_get makes) when the page is already gone at the
        # start; mid-run losses surface through the per-call provider instead.
        # After an error status the task may say to stop, so only the model's own browser tool call reopens a closed tab.
        start_page: Page | None = None
        start_tab_closed = False
        if starting_page is not None and starting_page.status is not None:
            start_page = await browser_state.get_working_page(prune_excess_pages=False)
            start_tab_closed = start_page is None and get_browser_connection_loss(browser_state) is None
        if start_page is None and not start_tab_closed:
            start_page = await browser_state.must_get_working_page()

        async def _page_provider() -> Any:
            if reading_passively():
                return await browser_state.get_working_page(prune_excess_pages=False)
            # must_get (not get): recovers a crashed/closed page via _reopen_lost_working_page,
            # matching the step engine's per-action re-acquisition; its raise on unrecoverable
            # loss is contained by the loop's per-tool-call error handling.
            return await browser_state.must_get_working_page()

        async def _fingerprint_page() -> Any:
            # get (not must_get): recovery at finish time could navigate and induce duplicate
            # actions, so a lost page yields None and the verdict is accepted as-is.
            return await browser_state.get_working_page()

        llm_key, llm_route_arm = await _resolve_task_v3_llm_key(task)
        llm_caller = LLMCaller(llm_key=llm_key)
        workflow_run_context = (
            app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(task.workflow_run_id)
            if task.workflow_run_id and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(task.workflow_run_id)
            else None
        )
        parameters = coerce_v3_parameters(task.navigation_payload)
        swapped_literal_tokens: frozenset[str] = frozenset()
        # A payload value equal to a secret becomes a placeholder; with Mask Secrets off, that is a new token judged as a
        # literal, and text made only from a username stays text. Only for tasks that can turn a placeholder back.
        if (task_block is not None or workflow_owned_recovery) and workflow_run_context is not None:
            if app.WORKFLOW_CONTEXT_MANAGER.secret_redaction_enabled_for_run(task.workflow_run_id):
                parameters = workflow_run_context.represent_plaintext_secrets_as_placeholders(parameters)
            else:
                parameters, swapped_literal_tokens = _represent_literals_as_new_placeholders(
                    workflow_run_context, parameters
                )
        context = skyvern_context.current()
        if starting_page is not None and starting_page.error is not None:
            # No tool saw this load fail, so its driver code is kept here the way navigate keeps a failed load's.
            await record_task_nav_error_code(task.task_id, starting_page.error)
        if (
            starting_page is not None
            and start_page is not None
            and not start_page.is_closed()
            and starting_page.still_showing is not None
            and not await starting_page.still_showing()
        ):
            starting_page = None
        turn_dom_arm: RunArm = "unrandomized"
        if context:
            # Once for the whole run, before anything reads it: the tool list is built from these reads,
            # and a value that could change afterwards would leave it describing a different run than the
            # one executing.
            await resolve_run_arm(
                context,
                DATE_SEGMENT_AIM_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_DATE_SEGMENT_AIM,
            )
            await resolve_run_arm(
                context,
                LOGIN_PACE_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_LOGIN_PACE,
                properties={"workflow_permanent_id": task.workflow_permanent_id or context.workflow_permanent_id or ""},
            )
            await resolve_run_arm(
                context,
                APPLICATION_CONTEXT_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_APPLICATION_CONTEXT,
            )
            await resolve_run_arm(
                context,
                GPT6_MIGRATION_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_GPT6_MIGRATION,
            )
            await resolve_run_arm(
                context,
                INVISIBLE_CAPTCHA_ABSENT_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_INVISIBLE_CAPTCHA_ABSENT,
            )
            await resolve_run_arm(
                context,
                CAPTCHA_LIMITS_OFF_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_CAPTCHA_LIMITS_OFF,
            )
            await resolve_run_arm(
                context,
                UPLOAD_READBACK_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_UPLOAD_READBACK,
            )
            await resolve_run_arm(
                context,
                CHOICE_GROUP_READBACK_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=settings.TASK_V3_CHOICE_GROUP_READBACK,
            )
            await resolve_run_arm(
                context,
                ANSWER_AUDIT_LOG_ONLY_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=False,
            )
            turn_dom_arm = await resolve_run_arm(
                context,
                TURN_DOM_FLAG,
                distinct_id=task.workflow_run_id or task.task_id,
                organization_id=task.organization_id,
                forced=False,
            )
        page_free_validation = bool(
            task_block is not None
            and task.task_type == TaskType.validation
            and context
            and context.validation_without_page_information
        )
        if task_block is not None and task.task_type == TaskType.validation and not page_free_validation:
            # Same evidence router v1 consults: a router-selected data-only validation goes
            # page-free on v3 too. Conservative — any router error keeps the page-aware path.
            try:
                router_result = await resolve_validation_evidence_route(
                    task=task,
                    step=step,
                    complete_criterion=task.complete_criterion.strip() if task.complete_criterion else None,
                    terminate_criterion=task.terminate_criterion.strip() if task.terminate_criterion else None,
                    # A separate masking pass from engine.py's; only the boolean route decision survives it,
                    # so nothing needs these opaque_url_ tokens to match the ones the engine later mints.
                    navigation_payload_str=json.dumps(mask_opaque_urls(parameters).masked) if parameters else "{}",
                    error_code_mapping_str=json.dumps(task.error_code_mapping) if task.error_code_mapping else None,
                    local_datetime=datetime.now(context.tz_info if context else None).isoformat(),
                )
                page_free_validation = bool(router_result.effective_without_page_information)
            except Exception:
                LOG.warning("task_v3 validation evidence router failed; staying page-aware", task_id=task.task_id)
        # Surface the customer's completion/termination criteria (trusted task config, like the navigation
        # goal). Withhold a complete_criterion flagged untrusted (LLM-derived from page content) so it can't be
        # injected into the goal raw — unreachable on v3 today, but keeps the boundary if a future change ever
        # routes such tasks here.
        goal_fields: dict[str, str | None] = {
            "navigation_goal": task.navigation_goal,
            "data_extraction_goal": task.data_extraction_goal,
            "complete_criterion": (
                None if context and context.complete_criterion_is_untrusted else task.complete_criterion
            ),
            "terminate_criterion": task.terminate_criterion,
        }

        block_renders = task_block.page_derived_renders if task_block is not None else {}

        def without_record(text: str) -> PageDerivedRender:
            # Outside a workflow the caller wrote every field.
            return NO_RENDER_RECORD if task.workflow_run_id else owner_render(text)

        page_derived_renders = {
            # Hidden as in the task row, which a render has to match to be trusted.
            name: replace(
                render,
                segments=skyvern_context.redact_new_account_passwords(render.segments),
                strict_segments=skyvern_context.redact_new_account_passwords(render.strict_segments),
            )
            for name, value in goal_fields.items()
            if value and (render := block_renders.get(name) or without_record(value))
        }
        presented_fields = {
            name: shown
            for name, value in goal_fields.items()
            if value and (shown := present_page_derived(name, value, page_derived_renders.get(name))) is not None
        }
        system_prompt_page_roots = (
            workflow_run_context.workflow_system_prompt_page_roots
            if workflow_run_context is not None and task.workflow_system_prompt
            else {}
        )
        system_prompt_render = without_record(task.workflow_system_prompt or "")
        if workflow_run_context is not None and task.workflow_system_prompt:
            notes_label = (task_block._notes_label or task_block.label) if task_block is not None else None
            system_prompt_render = workflow_run_context.system_prompt_render(task.workflow_system_prompt, notes_label)
        # Only the answer audit and the password tool read the goal by author. The acting model and the task row keep the
        # raw goal; the completion judge and the premise check read `checks_goal`.
        audit_goal_sources = goal_sources(goal_fields, presented_fields) if presented_fields else None
        if presented_fields or system_prompt_page_roots:
            withheld = {
                name: shown.reason or shown.presentation
                for name, shown in presented_fields.items()
                if shown.presentation != "quoted"
            }
            if system_prompt_page_roots:
                withheld["workflow_system_prompt"] = "system_prompt_page_roots"
            root_classes = {name: page_derived_renders[name].root_classes for name in presented_fields}
            root_classes["workflow_system_prompt"] = system_prompt_page_roots
            for field_name, roots in root_classes.items():
                for root, root_class in roots.items():
                    if root_class in UNVERIFIED_ROOT_CLASSES:
                        LOG.info(
                            "page_derived_unknown_root",
                            task_id=task.task_id,
                            field=field_name,
                            root=root,
                            reason=root_class,
                        )
            LOG.info(
                "taskv3 page-derived template",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                page_derived_fields=sorted(name for name, roots in root_classes.items() if roots),
                root_classes=root_classes,
                presentation={name: shown.presentation for name, shown in presented_fields.items()},
                span_count=sum(shown.spans for shown in presented_fields.values()),
                withheld_reasons=withheld,
            )

        def _login_identifier_tokens() -> Collection[str]:
            return app.WORKFLOW_CONTEXT_MANAGER.login_identifier_secret_ids_for_run(task.workflow_run_id)

        def _login_budget_exempt_tokens() -> Collection[str]:
            # A secret input is an identifier the block may enter many times, not a sign-in to ration, and a person
            # can type a code again. Both still count as secrets entered everywhere else, so the block's completion
            # stays with the running agent.
            if workflow_run_context is None:
                return frozenset()
            typed_codes = {token for token in workflow_run_context.typed_code_placeholders.values() if token}
            return secret_input_placeholders(workflow_run_context) | typed_codes

        async def _should_cancel() -> bool:
            return await self._task_run_stopped(task)

        # On the block, so a retry's output also names the passwords of the tries before it.
        typed_new_passwords = task_block._typed_new_account_passwords if task_block is not None else []

        async def _hand_over_new_account_password(password: str) -> None:
            typed = [*(made for made in typed_new_passwords if made != password), password]
            handed_over = with_password_record({}, typed)
            # The task's row last: the block's final output is built from it, and a failed write here types nothing.
            if task_block is not None and workflow_run_context is not None and task.workflow_run_id:
                await task_block.record_output_parameter_value(workflow_run_context, task.workflow_run_id, handed_over)
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=task.organization_id,
                extracted_information=handed_over["extracted_information"],
            )
            typed_new_passwords[:] = typed

        input_dispatch.start_login_pace(_should_cancel)

        download_id = resolve_run_download_id(context, fallback_run_id=task.task_id)
        attempt_started_at = await get_download_retry_started_at(
            organization.organization_id, resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
        )

        # Same baseline v1 takes before its per-step download check, so a file that was already
        # sitting in the run's download directory before this block started is never mistaken for
        # one this block produced.
        download_baseline_files: list[str] | None = None
        # Staged basenames are joined onto this dir so they match the full paths the finalizer diffs.
        workflow_download_directory: Path | None = None
        download_can_complete_blank_page = bool(
            task_block and (task_block.complete_on_download or task_block.download_suffix)
        )
        if task_block is not None and task.workflow_run_id:
            workflow_download_directory = get_path_for_workflow_download_directory(
                resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
            )
            if start_url_download is not None:
                # Taken before the start URL's own download, so that file counts as this block's.
                download_baseline_files = start_url_download.baseline
            else:
                download_baseline_files = list_files_in_directory(
                    workflow_download_directory, attempt_started_at=attempt_started_at
                )
                if task.browser_session_id:
                    needs_download_baseline = (
                        download_can_complete_blank_page or task_block.download_timeout is not None
                    )
                    try:
                        async with asyncio.timeout(None if needs_download_baseline else GET_DOWNLOADED_FILES_TIMEOUT):
                            for list_session_files in (
                                app.STORAGE.list_downloading_files_in_browser_session,
                                app.STORAGE.list_downloaded_files_in_browser_session,
                            ):
                                download_baseline_files.extend(
                                    await list_session_files(
                                        organization_id=organization.organization_id,
                                        browser_session_id=task.browser_session_id,
                                    )
                                )
                    except Exception:
                        if needs_download_baseline:
                            raise
                        LOG.warning("Task V3 could not baseline session downloads", task_id=task.task_id, exc_info=True)
                        download_baseline_files = None
                if download_baseline_files is not None:
                    download_baseline_files += [
                        normalize_download_identity(path)
                        for path in download_baseline_files
                        if path.endswith(BROWSER_DOWNLOADING_SUFFIX)
                    ]

        session_downloads = (
            start_url_download.session_downloads
            if start_url_download is not None
            else await self._watch_session_downloads(task, browser_state)
        )

        # Passed to the loop below as well, so a download wait caps itself at what's left
        # of the same deadline the loop enforces.
        loop_deadline_seconds = DEFAULT_DEADLINE_SECONDS
        loop_deadline_at = time.monotonic() + loop_deadline_seconds
        # Shared by every download wait and settle: a path that already hit DownloadFileMaxWaitingTime once
        # is excluded from later waits instead of being re-awaited on every subsequent action.
        download_wait_exhausted: set[str] = set()

        download_finalized = False
        capture_tally_before = (
            start_url_download.tally_before
            if start_url_download is not None and start_url_download.tally_before is not None
            else download_tally_for_context(browser_state.browser_context)
        )
        # Files settle already recorded, as the finalizer left them, so a later settle records only files new since.
        recorded_files: list[str] = []
        download_completion_reason: str | None = None
        landed_lines: list[str] = []

        # Owned here (not by the engine) so the final clean_up_task below can also exclude names
        # tools staged into the downloads dir this run, whether or not a download settle ever finalized.
        class _StagedDownloads(set[str]):
            # file_upload reports a basename for every source, but only http(s) sources are staged
            # into the downloads dir; a name that isn't there must not shadow a later real download.
            def add(self, name: str) -> None:
                if workflow_download_directory is not None and (workflow_download_directory / name).exists():
                    super().add(name)

        staged_downloads: set[str] = _StagedDownloads()

        def _start_url_files() -> set[str]:
            if start_url_download is None or workflow_download_directory is None:
                return set()
            landed = list_files_in_directory(workflow_download_directory, attempt_started_at=attempt_started_at)
            return {Path(path).name for path in new_downloads(landed, start_url_download.baseline)}

        # Frozen before the first action so a provider file an earlier block left is never this block's.
        provider_recovery: ProviderDownloadRecovery | None = None
        provider_source = (
            browser_state.browser_artifacts.get_action_download_source()
            if task_block is not None and task_block.complete_on_download and workflow_download_directory is not None
            else None
        )
        if provider_source is not None and workflow_download_directory is not None:
            provider_recovery = await ProviderDownloadRecovery.begin(
                provider_source,
                download_dir=workflow_download_directory,
                browser_context=browser_state.browser_context,
                deadline=time.monotonic() + min(PROVIDER_BASELINE_TIMEOUT_SECONDS, loop_deadline_at - time.monotonic()),
                # Only the browser state's current context has its source attached to these artifacts.
                source_for_context=lambda context: (
                    browser_state.browser_artifacts.get_action_download_source()
                    if context is browser_state.browser_context
                    else None
                ),
                own_files=_start_url_files,
            )
            # A file that landed while the provider baseline was awaited predates this block's first action,
            # whether or not the baseline read succeeded; a start URL's own download is this block's.
            if start_url_download is None:
                download_baseline_files = [
                    *(download_baseline_files or []),
                    *list_files_in_directory(workflow_download_directory, attempt_started_at=attempt_started_at),
                ]

        async def _canceled() -> bool:
            try:
                return await _should_cancel()
            except Exception:
                return False

        async def _blank_settle_should_stop() -> bool:
            return time.monotonic() >= loop_deadline_at or await _canceled()

        def _download_open() -> bool:
            tally = download_tally_for_context(browser_state.browser_context)
            return tally is not None and tally.downloading

        # After the download baselines, so that a file that lands during the wait counts as this block's.
        pending_load: str | None = None
        starts_blank = (
            start_page is not None
            and not page_free_validation
            and start_url_download is None
            and page_is_dead_blank(start_page)
        )
        if start_page is not None and not page_free_validation:
            pending_load = await stop_stalled_load(
                start_page,
                downloading=_download_open,
                download_seconds=(task_block.download_timeout if task_block else None) or BROWSER_DOWNLOAD_TIMEOUT,
                should_stop=_canceled,
            )
            # The loop counts its time from its own start, and the waits inside it have to end with it.
            loop_deadline_at = time.monotonic() + loop_deadline_seconds
            if start_page.is_closed():
                start_page = await browser_state.get_working_page(prune_excess_pages=False) or start_page
        # For a block without a url, task.url is the page's address when the task was created. It can change before the
        # block starts, such as when a bot check drops its token, and an outdated address reads as somewhere to go.
        starting_url = task.url
        if (
            task_block is not None
            and not task_block.url
            and start_page is not None
            and urlparse(start_page.url).scheme in ("http", "https")
        ):
            starting_url = start_page.url
        # A bare task's start URL is what its caller asked for, so it stays a destination.
        starting_url_is_current = (
            task_block is not None
            and starting_url is not None
            and start_page is not None
            and canonical_url(start_page.url) == canonical_url(starting_url)
        )

        def _provider_wait_seconds(block: BaseTaskBlock) -> float:
            return min(block.download_timeout or PROVIDER_DOWNLOAD_WAIT_SECONDS, loop_deadline_at - time.monotonic())

        native_download_attempt: NativeDownloadAttempt | None = None

        def _native_attempt_eligible() -> bool:
            artifacts = browser_state.browser_artifacts
            observer = artifacts.native_downloads
            if (
                native_download_attempt is None
                or observer is None
                or observer.attempt is not native_download_attempt
                or native_download_attempt.task_id != task.task_id
                or browser_state.browser_context is not observer.context
                or workflow_download_directory is None
                or observer.download_dir != workflow_download_directory.resolve()
                or task.browser_session_id
                or browser_session_id
                or artifacts.download_binding != DownloadBinding.RUN_DIR
                or artifacts.get_action_download_source() is not None
                or getattr(observer.context, "_skyvern_cdp_download_interceptor", None) is not None
                or getattr(observer.context, "_skyvern_external_browser", False) is True
            ):
                return False
            return True

        async def _native_failure_quiescent() -> bool:
            if not _native_attempt_eligible() or native_download_attempt is None:
                return False
            quiet = await native_download_attempt.failed_and_quiescent()
            return quiet and _native_attempt_eligible()

        files_known = workflow_download_directory is not None and download_baseline_files is not None

        async def _new_files(*, partials_too: bool = False) -> set[str]:
            # Same local-plus-session listing as the baseline. With partials it is a full record, so a failed lookup raises.
            if workflow_download_directory is None or download_baseline_files is None:
                return set()
            landed = set(list_files_in_directory(workflow_download_directory, attempt_started_at=attempt_started_at))
            if task.browser_session_id:
                session_files, _ = await scope_session_downloads(
                    organization_id=organization.organization_id,
                    browser_session_id=task.browser_session_id,
                    run_id=resolve_run_download_id(context, fallback_run_id=task.workflow_run_id),
                    attempt_started_at=attempt_started_at,
                    storage=app.STORAGE,
                    include_partials=partials_too,
                    raise_on_lookup_error=partials_too,
                )
                landed.update(session_files)
            return set(new_downloads(landed, download_baseline_files))

        async def _unfinalized_file_landed() -> bool:
            # No download settle finalized this block's file; clean_up_task below does. A partial is not a delivered file.
            landed = await _new_files()
            if workflow_download_directory is not None:
                landed -= {str(workflow_download_directory / name) for name in staged_downloads}
            return any(Path(name).suffix != BROWSER_DOWNLOADING_SUFFIX for name in landed)

        file_landed_at_start = False
        if starts_blank:
            try:
                file_landed_at_start = await _unfinalized_file_landed()
            except Exception:
                LOG.warning(
                    "task_v3 could not read which files landed at the start", task_id=task.task_id, exc_info=True
                )
        block_record: BlockRecord | None = None
        # A condition check and a page-free validation judge what they are given, and act on no page.
        if task_block is not None and not page_free_validation and not task_block.is_internal_evaluation:
            try:
                block_record = await read_block_record(task, true_condition_of(task, task_block, start_page))
            except Exception as exc:
                # No exc_info: the frames below hold the run's secrets.
                LOG.warning(
                    "task_v3 could not read what the earlier blocks recorded",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    error_type=type(exc).__name__,
                )
        framing = render_block_context(
            task,
            task_block,
            record=block_record,
            page_free_validation=page_free_validation,
            start_url_download=start_url_download,
            file_landed_at_start=file_landed_at_start,
        )
        directives = GoalDirectives(
            data_extraction_goal=goal_fields["data_extraction_goal"],
            extracted_information_schema=task.extracted_information_schema,
            complete_criterion=goal_fields["complete_criterion"],
            terminate_criterion=goal_fields["terminate_criterion"],
            # Validation only: that is the task type whose criteria a decision-maker weighs against
            # each other in both engines, and the only one this was measured on (SKY-16193).
            criteria_precedence=task.task_type == TaskType.validation,
            framing=framing,
            earlier_blocks=block_record,
            code_progress=recovery_code_progress,
            branch_check=task_block is not None and task_block.is_branch_check,
        )
        goal = compose_goal(goal_fields["navigation_goal"] or "", directives)
        # No check reads the earlier blocks' record: it holds page text, and what an earlier block did proves nothing of
        # this one.
        checks_goal = compose_goal(goal_fields["navigation_goal"] or "", replace(directives, earlier_blocks=None))

        download_wait: DownloadWait | None = None
        download_until: DownloadUntil | None = None
        download_settle: DownloadSettle | None = None
        # The name that a download's line gives, by the file's identity: recording the file can rename it.
        names_before_rename: dict[tuple[int, int, int, int], str] = {}
        unsaved_downloads: UnsavedDownloads | None = None
        untold_downloads: UntoldDownloads | None = None
        if task_block is not None and task_block.complete_on_download and task.workflow_run_id:
            complete_on_download_block = task_block

            def _kept_after_recording(recorded: list[str], outputs: list[str]) -> list[str]:
                # What still names a recorded file: its run-directory output, and a session id (never removed). A local
                # name the rename vacated is excluded no longer, so a later download saved under it is still new.
                return [*outputs, *(name for name in recorded if name.startswith(("s3://", "gs://", "azure://")))]

            def _download_lines(
                files: list[str], outputs: list[str], sizes: dict[str, int], heads: dict[str, bytes | None]
            ) -> list[str]:
                cell_copies = {Path(file).parent.name: Path(file) for file in outputs if is_cell_download_copy(file)}
                lines = []
                for file in files:
                    copy = (
                        cell_copies.get(browser_cell_download_artifact_id(file))
                        if is_browser_cell_download_uri(file)
                        else None
                    )
                    if copy is None:
                        lines.append(
                            downloaded_line(
                                Path(file).name,
                                sizes.get(file),
                                heads.get(file),
                                file.startswith(("s3://", "gs://", "azure://")),
                            )
                        )
                        continue
                    copy_size = None
                    with contextlib.suppress(OSError):
                        copy_size = copy.stat().st_size
                    lines.append(downloaded_line(copy.name, copy_size, read_download_head(copy)))
                return lines

            replay_drain_until: float | None = None

            async def _settle_context(browser_context: BrowserContext) -> None:
                async with settle_browser_downloads_for_context(browser_context, keep_producers=True):
                    pass

            async def _drain_held_replays() -> bool:
                """False when the run was canceled. A replay a hold admitted is a candidate before this verdict,
                not in cleanup after it; one in flight past the block's download timeout fails the verdict closed."""
                nonlocal replay_drain_until
                if replay_drain_until is None:
                    timeout = complete_on_download_block.download_timeout or BROWSER_DOWNLOAD_TIMEOUT
                    replay_drain_until = min(loop_deadline_at, time.monotonic() + timeout)
                drained: BrowserContext | None = None
                # Rechecked, so a context a reconnect hands the browser state during the wait is drained too.
                while (current := browser_state.browser_context) is not drained:
                    if not has_download_interceptor_for_context(current):
                        break
                    drained, drain = current, asyncio.ensure_future(_settle_context(current))
                    try:
                        # Polled like the download wait; a replay left in flight stays the interceptor's until teardown.
                        while (await asyncio.wait({drain}, timeout=1.0))[1]:
                            if await _should_cancel():
                                return False
                            if time.monotonic() >= replay_drain_until:
                                raise TimeoutError("a download this block's hold admitted is still in flight")
                    finally:
                        drain.cancel()
                        await asyncio.wait({drain})
                    drain.result()
                # Quiescent: a download begun after this gets its own window, as a new file does in the download wait.
                replay_drain_until = None
                return True

            def _local_sizes() -> dict[str, int]:
                assert workflow_download_directory is not None
                sizes: dict[str, int] = {}
                for f in list_files_in_directory(workflow_download_directory):
                    with contextlib.suppress(OSError):  # a file can vanish between the listing and the stat
                        sizes[f] = os.path.getsize(f)
                return sizes

            def _local_heads(before: list[str]) -> dict[str, bytes | None]:
                # Read before finalizing, which can rename a file away from the path it is listed under here. Only files
                # it can report as new are read: the directory holds every earlier file of the run.
                assert workflow_download_directory is not None
                listed = list_files_in_directory(workflow_download_directory, attempt_started_at=attempt_started_at)
                new = set(listed) - set(before)
                for f in new:
                    with contextlib.suppress(OSError):
                        names_before_rename[_file_identity(f)] = Path(f).name
                return {f: read_download_head(f) for f in new if Path(f).suffix != BROWSER_DOWNLOADING_SUFFIX}

            async def _settle_downloads(staged: frozenset[str]) -> str | None:
                nonlocal download_finalized, download_completion_reason, recorded_files, landed_lines
                assert workflow_download_directory is not None  # set alongside complete_on_download above
                if not await _drain_held_replays():
                    return None
                staged_paths = [str(workflow_download_directory / name) for name in sorted(staged)]
                if download_finalized:
                    # A candidate selected after a held finish lands after this block recorded its files. The files
                    # already recorded (their names before and after renaming) are excluded, so none is renamed, or a
                    # browser-session download re-fetched, twice; with none new this returns the recorded result.
                    recorded_now: list[str] = []
                    before = [*(download_baseline_files or []), *staged_paths, *recorded_files]
                    await wait_for_pending_renames(workflow_download_directory)
                    sizes = _local_sizes()
                    heads = _local_heads(before)
                    later = await self._finalize_downloaded_files_for_task(
                        task,
                        organization_id=organization.organization_id,
                        download_suffix=complete_on_download_block.download_suffix,
                        list_files_before=before,
                        randomize_if_missing=True,
                        attempt_started_at=attempt_started_at,
                        recorded_into=recorded_now,
                        validate_claimed_type=False,
                    )
                    if later:
                        recorded_files = [*recorded_files, *_kept_after_recording(later, recorded_now)]
                        landed_lines += _download_lines(later, recorded_now, sizes, heads)
                        download_completion_reason = "\n".join(landed_lines)
                        LOG.info("Task V3 download finalized", task_id=task.task_id, num_new_files=len(later))
                    return download_completion_reason
                cancelled = await self._wait_for_in_flight_downloads(
                    task,
                    complete_on_download_block,
                    organization.organization_id,
                    timeout_cap=loop_deadline_at - time.monotonic(),
                    exhausted=download_wait_exhausted,
                    should_cancel=_should_cancel,
                    attempt_started_at=attempt_started_at,
                    native_failure_quiescent=_native_failure_quiescent,
                )
                if cancelled:
                    # The run is being canceled; even if a file landed while we waited, don't
                    # finalize it into a `completed` result out from under the cancellation.
                    return None
                if provider_recovery is not None and await provider_recovery.recover(
                    staged=staged,
                    timeout=_provider_wait_seconds(complete_on_download_block),
                    should_cancel=_should_cancel,
                ):
                    return None
                await wait_for_pending_renames(workflow_download_directory)
                # Each wait can return without having checked; a cancel that landed meanwhile must not be
                # finalized into a `completed` result.
                if await _should_cancel():
                    return None
                recorded_now = []
                before = [*(download_baseline_files or []), *staged_paths]
                sizes = _local_sizes()
                heads = _local_heads(before)
                new_files = await self._finalize_downloaded_files_for_task(
                    task,
                    organization_id=organization.organization_id,
                    download_suffix=complete_on_download_block.download_suffix,
                    list_files_before=before,
                    randomize_if_missing=True,
                    attempt_started_at=attempt_started_at,
                    recorded_into=recorded_now,
                    validate_claimed_type=False,
                )
                if not new_files:
                    return None
                if context is not None:
                    context.download_completed_task_ids.add(task.task_id)
                download_finalized = True
                recorded_files = _kept_after_recording(new_files, recorded_now)
                landed_lines = _download_lines(new_files, recorded_now, sizes, heads)
                download_completion_reason = "\n".join(landed_lines)
                LOG.info(
                    "Task V3 download finalized",
                    task_id=task.task_id,
                    num_new_files=len(new_files),
                )
                return download_completion_reason

            download_settle = _settle_downloads

            async def _unsaved_downloads() -> dict[str, int]:
                tally_now = download_tally_for_context(browser_state.browser_context)
                unsaved = unsaved_downloads_since(capture_tally_before, tally_now)
                return {} if download_finalized or not unsaved or await _unfinalized_file_landed() else unsaved

            unsaved_downloads = _unsaved_downloads

            async def _untold_downloads(batch: str) -> dict[str, str]:
                if session_downloads is None or download_finalized or await _unfinalized_file_landed():
                    return {}
                untold, _ = await untold_session_downloads(session_downloads, finishing=True, batch=batch)
                session_downloads.told.update(untold)
                return untold

            untold_downloads = _untold_downloads
        if (
            task_block is not None
            and (task_block.complete_on_download or task_block.download_timeout is not None)
            and task.workflow_run_id
        ):
            # As in v1, a download an action started lands (or hits download_timeout) before the model's next
            # turn, so the next result can report it; the wait never ends the run or blocks finish.
            wait_only_block = task_block

            async def _download_wait() -> None:
                if await self._wait_for_in_flight_downloads(
                    task,
                    wait_only_block,
                    organization.organization_id,
                    timeout_cap=loop_deadline_at - time.monotonic(),
                    exhausted=download_wait_exhausted,
                    should_cancel=_should_cancel,
                    attempt_started_at=attempt_started_at,
                    # Only a complete_on_download block has the failure watch that tells the model why it ended early.
                    native_failure_quiescent=_native_failure_quiescent
                    if wait_only_block.complete_on_download
                    else None,
                    session_downloads=session_downloads,
                ):
                    return
                # A vendor session can keep a file its replay could not fetch; reading it back into the run dir is
                # what lets the next result name it.
                if provider_recovery is not None and wait_only_block.complete_on_download:
                    await provider_recovery.recover(
                        staged=staged_downloads,
                        timeout=_provider_wait_seconds(wait_only_block),
                        should_cancel=_should_cancel,
                    )

            download_wait = _download_wait
            # V1's no-signal rule for a download action: the block's download_timeout capped at the grace time.
            no_signal_seconds = (
                min(float(wait_only_block.download_timeout), BROWSER_DOWNLOAD_NO_SIGNAL_GRACE_TIME)
                if wait_only_block.download_timeout is not None
                else BROWSER_DOWNLOAD_NO_SIGNAL_GRACE_TIME
            )

            async def _download_until(arrived: Callable[[], Awaitable[bool]]) -> None:
                deadline = time.monotonic() + min(no_signal_seconds, loop_deadline_at - time.monotonic())
                while not await arrived() and not await _should_cancel():
                    # A vendor session keeps the file, so no arrival shows here. The browser's download ending without
                    # a file is the signal, and download_wait then reads the file back.
                    if provider_recovery is not None and provider_recovery.download_lost():
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    await asyncio.sleep(min(_IN_FLIGHT_DOWNLOAD_CANCEL_POLL_SECONDS, remaining))

            download_until = _download_until

        # Honor a step cap (per-request override, task, or org, else the same MAX_STEPS_PER_RUN default
        # the step engine uses) as the ACTION-round budget: a v3 step is one action round (a turn that
        # mutates the page), matching a step-engine step, so perception rounds (observe/get_html) don't
        # consume it. The turn / tool-call runaway guards are sized off that cap so they only catch a
        # no-progress spiral, never binding before the action budget on a productive run.
        step_cap = (
            (context.max_steps_override if context else None)
            or task.max_steps_per_run
            or organization.max_steps_per_run
            or settings.MAX_STEPS_PER_RUN
        )
        # An action or validation block owns its small budget deliberately; every other cap is sized in
        # step-engine steps, which starves the less round-efficient v3 loop. Either signal alone marks
        # the budget as owned — the block class settles it when task_type was left at its `general`
        # default, which would otherwise floor an action block to many times its intended rounds.
        atomic_block_budget = task_block is not None and (
            isinstance(task_block, (ActionBlock, ValidationBlock))
            or (task.task_type or TaskType.general) != TaskType.general
        )
        if not atomic_block_budget:
            floored_step_cap = max(step_cap, MIN_ACTION_STEPS)
            if floored_step_cap != step_cap and task_block is not None:
                LOG.info(
                    "task_v3 raised a block's action-step budget to the v3 floor",
                    log_code="taskv3_action_budget_floored",
                    task_id=task.task_id,
                    block_label=task_block.label,
                    block_type=task_block.block_type,
                    configured_step_cap=step_cap,
                    floored_step_cap=floored_step_cap,
                )
            step_cap = floored_step_cap
        customer_step_limit: int | None = None
        if workflow_owned_recovery:
            organization_step_limit = organization.max_steps_per_run
            if organization_step_limit == DEFAULT_MAX_STEPS_PER_RUN_FOR_ORGANIZATION:
                organization_step_limit = None
            customer_step_limit = (context.max_steps_override if context else None) or organization_step_limit
            if customer_step_limit:
                step_cap = min(step_cap, customer_step_limit)
        workflow_step_ceiling: int | None = None
        if task_block is not None or workflow_owned_recovery:
            # The org's workflow-run-wide step ceiling binds v3 blocks too: an action round is the
            # budget unit (round-stamped action rows make prior v3 rounds count exactly).
            workflow_run_budget = await self._check_workflow_run_step_budget(organization, task)
            if workflow_run_budget is not None:
                total_workflow_run_steps, max_steps_per_workflow_run = workflow_run_budget
                # The count already includes THIS block's freshly created Step(order=0), which has
                # performed nothing yet — credit it back so a cap of N allows N actual rounds.
                remaining_workflow_steps = max_steps_per_workflow_run - max(0, total_workflow_run_steps - 1)
                if remaining_workflow_steps <= 0:
                    LOG.info(
                        "task_v3 block not started: workflow-run max steps reached",
                        task_id=task.task_id,
                        total_workflow_run_steps=total_workflow_run_steps,
                        max_steps_per_workflow_run=max_steps_per_workflow_run,
                    )
                    step = await self.update_step(step, status=StepStatus.failed, is_last=True)
                    task = await self.update_task(
                        task,
                        status=TaskStatus.failed,
                        failure_reason=f"Workflow run reached the maximum steps ({max_steps_per_workflow_run})",
                    )
                    await self.clean_up_task(
                        task=task,
                        last_step=step,
                        api_key=api_key,
                        need_call_webhook=True,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                    )
                    return step, task
                step_cap = min(step_cap, remaining_workflow_steps)
                workflow_step_ceiling = remaining_workflow_steps
        workflow_pool_ceiling = workflow_step_ceiling
        # A block that owns a deliberately small budget (action/validation) keeps it, and a recovery stays within
        # the customer's own limit: the hard ceiling refuses any in-loop extension past that.
        own_step_ceiling = step_cap if atomic_block_budget else customer_step_limit
        if own_step_ceiling:
            workflow_step_ceiling = (
                own_step_ceiling if workflow_step_ceiling is None else min(workflow_step_ceiling, own_step_ceiling)
            )
        max_turns, max_tool_calls, max_tokens = taskv3_runaway_backstops(step_cap)
        if max_tokens == MAX_TOKENS_CEILING:
            # A step cap large enough to hit the token ceiling silently re-caps the run's tokens; make
            # that observable so a recurrence of the flat-ceiling failure mode is found here, not by
            # canary failure analysis.
            LOG.info(
                "task_v3 token backstop clamped at its ceiling",
                log_code="taskv3_token_backstop_clamped",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                step_cap=step_cap,
                max_tokens=max_tokens,
            )
        # Per-action persistence (parity with the step engine): the loop hands us the batch's actions
        # as it dispatches them, and we persist one DB row + screenshot per hand-off, so the Task
        # API's action_screenshot_urls and GET /tasks/{id}/actions are populated for v3 and the run
        # view shows a long batch progressing instead of publishing it all at once (SKY-18164).
        # Additive and best-effort — billing still meters off outcome.billable_actions below.
        v3_persisted_actions: list[Action] = []
        v3_round_index = 0
        v3_round_billed = False
        v3_screenshot_paint_state = _V3ScreenshotPaintState(remaining_seconds=_V3_SCREENSHOT_PAINT_RUN_BUDGET_SECONDS)

        def _close_v3_action_round() -> None:
            nonlocal v3_round_index, v3_round_billed
            # One budget unit per CHARGED round, not per action: every row a round produced shares
            # the index, so it advances only once the round closes.
            if v3_round_billed:
                v3_round_index += 1
            v3_round_billed = False

        # One step row per loop turn beside this block's own `step`: the turn's model call, its tool calls and the
        # action rows it wrote land on it. `step` keeps the run's status, billing and step-budget unit.
        v3_turn_step: Step | None = None
        v3_turn_step_open = False
        # A randomized arm decides; an unrandomized run (self-hosted, a failed evaluation) falls back to the env
        # rate, salted so this sample is independent of the pre-submit one, which buckets the same run key.
        turn_dom_sampled = run_arm_enabled(TURN_DOM_FLAG, forced=False) or (
            turn_dom_arm == "unrandomized"
            and is_run_sampled(
                f"turn_dom:{task.workflow_run_id or task.task_id}", settings.TASK_V3_TURN_DOM_SAMPLE_RATE
            )
        )
        turn_dom = (
            TurnDomCapture(
                functools.partial(_read_page_html, browser_state),
                app.ARTIFACT_MANAGER.accumulate_html_scrape_to_archive,
            )
            if not page_free_validation and turn_dom_sampled
            else None
        )

        async def _on_turn_start(turn: int) -> Step | None:
            turn_step = await _open_v3_turn_step(turn)
            if turn_dom is not None:
                turn_dom.start(turn_step, turn)
            return turn_step

        async def _open_v3_turn_step(turn: int) -> Step | None:
            nonlocal v3_turn_step, v3_turn_step_open
            v3_turn_step, v3_turn_step_open = None, False
            try:
                async with asyncio.timeout(_TASKV3_TURN_STEP_WRITE_TIMEOUT_SECONDS):
                    v3_turn_step = await app.DATABASE.tasks.create_step(
                        task_id=task.task_id,
                        order=turn,
                        # The LLM layer reads the attributed step's retry_index to decide whether to send screenshots.
                        retry_index=step.retry_index,
                        organization_id=task.organization_id,
                        status=StepStatus.running,
                        created_by=TASK_V3_TURN_STEP_CREATED_BY,
                    )
            except Exception:
                # The turn's model call and rows then land on the block's step, as before turn steps existed.
                LOG.warning("task_v3 failed to create turn step", task_id=task.task_id, turn=turn, exc_info=True)
                v3_turn_step = None
                return None
            v3_turn_step_open = True
            return v3_turn_step

        async def _finish_v3_turn_step(status: StepStatus, record: TurnRecord | None) -> None:
            nonlocal v3_turn_step_open
            if v3_turn_step is None or not v3_turn_step_open:
                return
            v3_turn_step_open = False
            with contained_effect("task_v3 turn duration log", task_id=task.task_id):
                LOG.info(
                    "Task V3 turn duration metrics",
                    duration_seconds=(datetime.now(UTC) - v3_turn_step.created_at.replace(tzinfo=UTC)).total_seconds(),
                    llm_seconds=record.llm_seconds if record else None,
                    tool_seconds=(
                        sum(call.duration_seconds for call in record.tool_calls if call.duration_seconds is not None)
                        if record
                        else None
                    ),
                    tool_call_count=len(record.tool_calls) if record else None,
                    step_status=status,
                    turn=v3_turn_step.order,
                    turn_step_id=v3_turn_step.step_id,
                    organization_id=task.organization_id,
                )
            with contained_effect("task_v3 turn step finish", task_id=task.task_id, step_id=v3_turn_step.step_id):
                async with asyncio.timeout(_TASKV3_TURN_STEP_WRITE_TIMEOUT_SECONDS):
                    await app.DATABASE.tasks.finish_step(
                        task_id=task.task_id,
                        step_id=v3_turn_step.step_id,
                        organization_id=task.organization_id,
                        write_authority_for_run=run_write_authority,
                        status=status,
                        output=AgentStepOutput(
                            llm_seconds=record.llm_seconds if record else None,
                            tool_calls=record.tool_calls if record else None,
                            page_dom=turn_dom.turn_output() if turn_dom is not None else None,
                        ),
                    )
            if turn_dom is not None:
                # A sampled run keeps each turn durable as it ends; the rest share the block's ZIP.
                app.ARTIFACT_MANAGER.flush_step_archive_in_background(v3_turn_step)

        async def _on_turn_end(record: TurnRecord) -> None:
            if record.outcome_status == "canceled":
                status = StepStatus.canceled
            elif record.outcome_status == "loop_error":
                status = StepStatus.failed
            else:
                status = StepStatus.completed
            await _finish_v3_turn_step(status, record)

        async def _on_action_round(
            round_actions: list[RoundAction], turn_reasoning: str | None, /, *, round_done: bool
        ) -> None:
            try:
                if round_actions:
                    await _persist_v3_action_rows(round_actions, turn_reasoning)
            finally:
                # In a `finally` so a persist that raised anyway cannot leave the index behind and
                # make the next round's rows share this one's.
                if round_done:
                    _close_v3_action_round()

        async def _store_press_picture(picture: bytes) -> str | None:
            return await app.ARTIFACT_MANAGER.create_artifact(
                step=v3_turn_step or step, artifact_type=ArtifactType.SCREENSHOT_PRE_SUBMIT, data=picture
            )

        action_places: ActionPlaces | None = None
        if not page_free_validation and app.AGENT_FUNCTION.may_record_runs(task.organization_id):
            action_places = ActionPlaces(
                browser_state,
                _store_press_picture,
                functools.partial(app.DATABASE.workflow_params.update_action_places, task.organization_id),
            )

        async def _persist_v3_action_rows(round_actions: list[RoundAction], turn_reasoning: str | None) -> None:
            nonlocal v3_round_billed
            screenshot_artifact_id: str | None = None
            try:
                # A tool call returns as soon as the page accepts it, so a navigating click leaves this
                # capture racing the next paint and it lands on a blank page (SKY-18163). Settle first,
                # bounded, the way the step engine's own post-action capture does.
                screenshot = await _take_v3_post_action_screenshot(
                    browser_state,
                    v3_screenshot_paint_state,
                    fields=[action.place for action in round_actions if isinstance(action.place, FilledField)],
                )
                screenshot_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                    step=v3_turn_step or step, artifact_type=ArtifactType.SCREENSHOT_ACTION, data=screenshot
                )
                if action_places is not None:
                    action_places.picture_stored(screenshot, screenshot_artifact_id)
            except Exception:
                LOG.warning("task_v3 failed to capture post-action screenshot", task_id=task.task_id, exc_info=True)
            secret_values = _taskv3_row_secret_values(task.workflow_run_id)
            placeholder_ids = app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(task.workflow_run_id)
            if turn_reasoning:
                if secret_values:
                    # Default (substring) matching: turn text is free-form prose, where a long secret
                    # can be glued to adjacent alphanumerics — boundary anchoring would let it through.
                    turn_reasoning = redact_secrets_from_text(
                        turn_reasoning, secret_values, placeholder_ids=placeholder_ids
                    )
                turn_reasoning = turn_reasoning[:_TASKV3_REASONING_MAX_CHARS]
            for round_action in round_actions:
                v3_round_billed = v3_round_billed or round_action.billable
                # A row that bills nothing rides the LAST consumed index (or the block step's own
                # order 0) the way the decision row below does: the workflow-run step budget counts
                # distinct (task_id, step_order) pairs, and a fresh index nothing later claims would
                # open one of its own. Read per row because a row publishes before the rest of its
                # batch has run, so it cannot see whether a later call bills.
                row_step_order = v3_round_index if v3_round_billed else max(v3_round_index - 1, 0)
                name, args, succeeded = round_action.tool, round_action.args, round_action.succeeded
                try:
                    tool_args = _redact_tool_args(
                        args if isinstance(args, dict) else {}, secret_values, placeholder_ids
                    )
                    selector = tool_args.get("selector", "")
                    drop_target = f" onto {tool_args['target']}" if name == "drag" and tool_args.get("target") else ""
                    row_response = _taskv3_row_response(round_action.outcome) if round_action.outcome else None
                    if row_response is not None:
                        # The outcome carries page-supplied URLs the arg redaction above never saw, and a
                        # landing URL's query routinely holds the credential itself (a sign-in link's token).
                        if secret_values:
                            row_response = redact_secrets_from_text(
                                row_response, secret_values, boundary_all_lengths=True, placeholder_ids=placeholder_ids
                            )
                    elif name == "navigate" and round_action.error:
                        # A navigation that never loaded, or whose URL was refused, reached no page and
                        # reports no outcome: the tool's own error is all the row can say, and without it the
                        # customer reads a failed navigation with no reason. Free-form prose, so it is matched the way the
                        # turn text is rather than the way the URL line above is.
                        row_response = round_action.error
                        if secret_values:
                            row_response = redact_secrets_from_text(
                                row_response, secret_values, placeholder_ids=placeholder_ids
                            )
                    if row_response is not None:
                        row_response = row_response[:_TASKV3_RESPONSE_MAX_CHARS]
                    action = _taskv3_action_for_tool_call(
                        name,
                        tool_args,
                        status=ActionStatus.completed if succeeded else ActionStatus.failed,
                        response=row_response,
                        organization_id=task.organization_id,
                        workflow_run_id=task.workflow_run_id,
                        task_id=task.task_id,
                        step_id=(v3_turn_step or step).step_id,
                        # Round index, not the turn step's order: makes each BILLABLE v3 action
                        # ROUND count as one unit of the workflow-run step budget (distinct (task,
                        # order) pairs).
                        step_order=row_step_order,
                        action_order=len(v3_persisted_actions),
                        description=f"{TASK_V3_ACTION_DESCRIPTION_PREFIX}{name} {selector}{drop_target}".strip(),
                        screenshot_artifact_id=screenshot_artifact_id,
                        reasoning=turn_reasoning,
                        intention=_taskv3_row_intention(task, round_action, secret_values, tool_args),
                        field_type=round_action.field_type,
                        target=_taskv3_row_target(task, round_action, secret_values),
                        sent_form=(round_action.place is not None and round_action.place.sends_form)
                        if action_places is not None
                        else None,
                        holds_hidden_value=round_action.holds_hidden_value,
                        **(
                            await action_places.for_row(round_action.place, screenshot_artifact_id)
                            if action_places is not None
                            else {}
                        ),
                    )
                    v3_persisted_actions.append(action)
                    row = await app.DATABASE.workflow_params.create_action(
                        action=action_for_multi_field_totp_persistence(
                            action, app.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run(action.workflow_run_id)
                        )
                    )
                    if action_places is not None:
                        await action_places.row_written(round_action.place, row.action_id)
                except Exception:
                    LOG.warning("task_v3 failed to persist action row", task_id=task.task_id, exc_info=True)

        pre_submit_ring: PreSubmitCaptureRing | None = None
        pre_submit_url_display: UrlDisplay | None = None
        if not page_free_validation and is_run_sampled(
            task.workflow_run_id or task.task_id, settings.TASK_V3_PRE_SUBMIT_CAPTURE_SAMPLE_RATE
        ):
            # Shot on the page the DOM came from, so the pair is one frame; browser_state's own
            # screenshot path may recover a lost page or hide the cursor overlay, and a capture must
            # never touch the page.
            # The header shows the page's URL by the browser tools' own rule, bound once the engine builds them.
            pre_submit_url_display = UrlDisplay()
            pre_submit_ring = PreSubmitCaptureRing(
                _fingerprint_page, pre_submit_screenshot, display_url=pre_submit_url_display
            )

        async def _persist_pre_submit_frames() -> None:
            if pre_submit_ring is None:
                return

            async def _write(kind: str, data: bytes) -> str | None:
                artifact_type = ArtifactType.HTML_PRE_SUBMIT if kind == "html" else ArtifactType.SCREENSHOT_PRE_SUBMIT
                return await app.ARTIFACT_MANAGER.create_artifact(step=step, artifact_type=artifact_type, data=data)

            await pre_submit_ring.persist(_write)

        # Disambiguates multi-credential TOTP the way v1's action handler does (handler.py
        # get_actual_value_of_parameter_if_secret), but resolved once per block instead of per keystroke:
        # only an unambiguous single login credential is worth pinning for the whole loop.
        credential_parameter_key: str | None = None
        login_credential_keys = (
            [
                parameter.key
                for parameter in task_block.parameters
                if parameter.parameter_type.is_login_credential()
                or (
                    isinstance(parameter, WorkflowParameter)
                    and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
                )
            ]
            if task_block is not None
            else list(recovery_credential_parameter_keys or [])
        )
        if len(login_credential_keys) == 1:
            credential_parameter_key = login_credential_keys[0]
        allowed_credential_keys = (
            block_credential_parameter_keys(task_block, task.workflow_run_id)
            if task_block is not None
            else recovery_credential_parameter_keys
        )
        release_guard: CredentialReleaseGuard | None = None
        confined = confines_task_credentials_to_saved_sites(task, task_block)
        if task_block is None and workflow_owned_recovery:
            release_guard = recovery_credential_release_guard(
                task,
                recovery_release_parameter_keys or recovery_credential_parameter_keys,
                enforce_vault_sites=recovery_enforce_vault_sites,
            )
        elif confined:
            # Script mode hides a block's own credential scope, so a confined run arms every credential it holds.
            release_guard = recovery_credential_release_guard(
                task,
                run_credential_parameter_keys(task.workflow_run_id),
                enforce_vault_sites=True,
                refuse_siteless=True,
            )
            hold_run_secrets_back(task.workflow_run_id, release_guard)

        # One cheap DOM sample per call: a content hash plus length and element count, so a swap
        # that preserves the page's shape still changes the fingerprint. A lost page returns None
        # (nothing to verify; accept the verdict as-is). Errors propagate: the finish gate treats
        # them as unknown, never as settled. Timing and its deadline/cancellation bounds live with
        # the gate, not here. Built for both populations — the failure-evidence gate needs a sampler
        # to run at all — over the same page accessor each population's tools use, so the evidence
        # is sampled from the page the model actually acted on.
        # Field values are hashed separately: typing sets the value IDL property, which innerHTML
        # serialization does not reflect, so a form being filled would otherwise read as frozen.
        # Open shadow roots are traversed for the same reason — the tools pierce them, so work
        # inside a shadow widget must move the fingerprint too (closed roots stay invisible).

        _DOCUMENT_NONCE_JS = (
            "() => { if (!window.__skyvern_doc_nonce) window.__skyvern_doc_nonce = String(Math.random());"
            " return window.__skyvern_doc_nonce; }"
        )

        async def _page_fingerprint(mask_ticks: bool = False, action_effect: bool = False) -> str | None:
            peek = await _fingerprint_page()
            if peek is None:
                return None
            own = await peek.evaluate(_PAGE_FINGERPRINT_PROBE_JS, mask_ticks)
            # The completion-side settle deferral rides this, and it is a LIVE gate rather than only the
            # shadow stall measurement: a main-frame-only fingerprint reads a page whose child frame is
            # still rendering as settled. When work can happen in a frame, whatever judges that work has
            # to look there.
            frames, _skipped, unjudged = await _observable_child_frames(peek)
            # The action-effect check reads "changed" as permission to offer completion, so a frame that is read in
            # one sample only, dropped here or failing below, must not pass for an effect.
            if action_effect and unjudged:
                return None
            # Plus every realm the run already acted in, which the observable set does not contain:
            # it drops a hidden host and caps at OBSERVE_FRAME_MAX, so a frame the app hides WHILE it
            # submits leaves both samples equal and the deferral accepts a completed verdict over work
            # still in flight. Sampling what was acted in is the same record-don't-scan rule the other
            # frame guards use, and it cannot grow with the page's frame count.
            frames = list(frames) + [realm for realm in _recorded_work_frames(peek) if realm not in frames]
            parts = [own or ""]
            for frame in frames:
                # The work ledger keeps a realm after its frame is gone; a fixed stand-in keeps that from failing
                # every later sample.
                if action_effect and frame.is_detached():
                    parts.append("detached")
                    continue
                try:
                    parts.append(str(await frame.evaluate(_PAGE_FINGERPRINT_PROBE_JS, mask_ticks) or ""))
                except Exception:
                    if action_effect:
                        return None
                    # A frame that will not answer contributes nothing rather than costing the page's
                    # own fingerprint -- the deferral still has the main document to judge.
                    LOG.debug("taskv3 page fingerprint could not read a child frame", exc_info=True)
            return "\n".join(parts)

        async def _settle_fingerprint() -> str | None:
            return await _page_fingerprint(mask_ticks=True)

        async def _action_effect_fingerprint() -> str | None:
            return await _page_fingerprint(mask_ticks=True, action_effect=True)

        # Document identity, not content: a failed call's leftover text or open menu changes the DOM
        # without re-mapping other selectors, while a navigation or reload (which does) wipes the nonce.
        # The loop takes the part after the last "|" as the document's id.
        async def _page_probe() -> str | None:
            peek = await _fingerprint_page()
            if peek is None:
                return None
            nonce = await peek.evaluate(_DOCUMENT_NONCE_JS)
            return f"{peek.url}|{nonce}"

        async def _running_captcha_token_requests() -> list[float] | None:
            page = await browser_state.get_working_page(prune_excess_pages=False)
            return None if page is None else await app.AGENT_FUNCTION.running_captcha_token_requests(page)

        async def _reload_page() -> None:
            # Observed by the action policy like the legacy internal refresh; the loop records it in
            # the action round.
            preflight_action(
                ReloadPageAction(
                    reasoning="a page-level handler requested a refresh",
                    organization_id=task.organization_id,
                    workflow_run_id=task.workflow_run_id,
                    task_id=task.task_id,
                    step_id=step.step_id,
                ),
                await _fingerprint_page(),
                site="internal_refresh",
            )
            await browser_state.reload_page()

        async def _restore_page_url(page: Any, url: str) -> None:
            # Not `reload_page`: the tab is blanked in place, so reloading it reloads `about:blank`.
            await browser_state.navigate_to_url(page=page, url=url)

        def _download_attempts() -> int | None:
            # The interceptor counts an attempt before it checks for a byte-identical file already on
            # disk, so this still moves for a deduplicated download -- which leaves no filesystem
            # trace at all. Attached dynamically to the Playwright context, hence the getattr chain
            # (the same access `real_browser_state` uses); absent interceptor simply yields None.
            context = browser_state.browser_context
            interceptor = getattr(context, "_skyvern_cdp_download_interceptor", None) if context else None
            attempts = getattr(interceptor, "_download_index", None)
            return attempts if isinstance(attempts, int) else None

        # Whether the control the run CLICKED is still in flight. Scoped to that one control on
        # purpose: "is anything on this page busy?" strands a finished run on an unrelated upload
        # widget or a stale modal the app left in the DOM. Narrow for the same reason -- every
        # widening is a way to hold a run that succeeded.
        async def _pending_marker(selector: str) -> str | None:
            peek = await _fingerprint_page()
            if peek is None:
                return None
            return await pending_marker(peek, selector)

        resolve_typed_text = None
        if task_block is not None or workflow_owned_recovery:
            # Local import: handler.py transitively imports this module (agent registration), so a
            # top-level import would be circular; matches this function's other lazy imports.
            from skyvern.webeye.actions.handler import get_actual_value_of_parameter_if_secret_with_task

            def resolve_typed_text(text: str) -> Any:
                return get_actual_value_of_parameter_if_secret_with_task(task, text)

        prev_active_credential_parameter_key = context.active_credential_parameter_key if context else None
        if context and credential_parameter_key is not None:
            context.active_credential_parameter_key = credential_parameter_key
        observer = browser_state.browser_artifacts.native_downloads
        if (
            isinstance(observer, NativeDownloads)
            and observer.context is browser_state.browser_context
            and task_block is not None
            and not task.browser_session_id
            and not browser_session_id
        ):
            native_download_attempt = observer.begin_attempt(task.task_id)
        try:
            # Built AFTER the credential pin: the code-source check (has_credential_totp_candidate)
            # must see the pinned key, or a multi-credential context reads as having no code source.
            # No page provider in page-free mode: the sign-in-link tool navigates, and a run that
            # structurally never touches the live DOM must not be offered it.
            verification_state = VerificationState(
                task=task,
                totp_min_remaining_seconds=settings.TOTP_MULTI_FIELD_MIN_REMAINING_SECONDS,
            )
            asks_person = await app_asks_person(
                task.workflow_run_id, task.totp_identifier, task.totp_verification_url, task.otp_request_id
            )
            auth_tools, auth_guidance = build_auth_tools(
                task,
                None if page_free_validation else _page_provider,
                state=verification_state,
                allowed_credential_parameter_keys=allowed_credential_keys,
                bind_credential_codes=confined,
                deadline_at=loop_deadline_at,
                asks_person=asks_person,
            )
            if directives.branch_check:
                # Signing in is a block's work. A check can't type a code, and a link takes it to another page.
                auth_tools, auth_guidance = [], ""
            # Offered on any page-aware run (a captcha can appear mid-run, so there is no build-time
            # source to gate on); solving routes through the AGENT_FUNCTION seam (OSS no-op, cloud solves).
            # Withheld in page-free mode: like browser_tools, a page-operating tool must not be offered
            # when the run structurally never touches the live DOM.
            captcha_tools: list[Any] = []
            captcha_guidance = ""
            if not page_free_validation:
                captcha_tools, captcha_guidance = build_captcha_tools(
                    task, _page_provider, organization_id=organization.organization_id
                )
            capture_tools = (
                build_recovery_capture_tools(recovery_capture_publisher, _page_provider)
                if workflow_owned_recovery and recovery_capture_publisher is not None and not page_free_validation
                else []
            )
            workflow_system_guidance = task.workflow_system_prompt
            block_type = str(task_block.block_type) if task_block is not None else None
            extraction_requested = bool(task.data_extraction_goal or task.extracted_information_schema)
            # Not on validation: there the criterion is the question itself, and its terminate is the answer.
            stop_check_criteria = (
                (goal_fields["complete_criterion"] or "", goal_fields["terminate_criterion"])
                if task.task_type != TaskType.validation
                else None
            )
            # A block that completes on a download is not done by its one action, so it gets no completion offer;
            # every action block still gets the reserve for its own action.
            single_action_block = isinstance(task_block, ActionBlock) and not task_block.complete_on_download
            target_action_reserve = 0
            if isinstance(task_block, ActionBlock):
                # The pinned ceiling above refuses the extension; the reserve answers to the org's run-wide pool.
                target_action_reserve = ACTION_BLOCK_TARGET_ACTION_RESERVE
                if workflow_pool_ceiling is not None:
                    target_action_reserve = max(0, min(target_action_reserve, workflow_pool_ceiling - step_cap))
            block_completion_judge: GoalJudge | None = None
            if single_action_block:
                # The run's own model, on its non-flex twin as flex queueing outlasts the judge's timeout.
                # Without a judge the block's step-cap completion is never offered.
                # The registry key: an OpenRouter caller rewrites llm_key to the bare model id.
                run_key = llm_caller.original_llm_key
                twin_key = app.AGENT_FUNCTION.get_standard_tier_twin_llm_key(run_key)
                block_judge_key = twin_key if twin_key and LLMConfigRegistry.is_registered(twin_key) else run_key
                block_judge_skip = (
                    "screenshots_disabled"
                    if context is not None and not context.llm_screenshots_enabled_for_prompt()
                    else _goal_judge_key_skip_reason(block_judge_key)
                )
                if block_judge_skip is not None:
                    LOG.info(
                        "taskv3 block completion judge skipped",
                        task_id=task.task_id,
                        reason=block_judge_skip,
                        judge_key=block_judge_key,
                    )
                else:
                    assert block_judge_key is not None
                    block_completion_judge = _build_task_v3_goal_judge(
                        judge_key=block_judge_key,
                        task=task,
                        step=step,
                        browser_state=browser_state,
                        peek_page=_fingerprint_page,
                        prompt_name=BLOCK_COMPLETION_CHECK_PROMPT_NAME,
                    )

            async def _completion_gate() -> bool:
                try:
                    return await app.AGENT_FUNCTION.gate_step_completion(
                        task=task,
                        step=step,
                        task_block=task_block,
                        page=await browser_state.get_working_page(),
                        browser_state=browser_state,
                    )
                except (CompletionGateTerminationError, StepTerminationError):
                    # The gate's verdict ends the run with its own reason, not a code status the model saw earlier.
                    verification_state.last_status = None
                    raise

            async def _blank_tab() -> str | None:
                # A delivered file met the goal, and the tab it opened is routinely left blank.
                if download_finalized or (task_block and task_block._allow_blank_start):
                    return None
                try:
                    page = await _v3_page_left_blank(
                        await _fingerprint_page(), _fingerprint_page, _blank_settle_should_stop
                    )
                    if page is None or (download_can_complete_blank_page and await _unfinalized_file_landed()):
                        return None
                    shows_nothing = await tab_shows_nothing(page)
                    if shows_nothing is False:
                        return None
                except Exception:
                    LOG.warning("task_v3 could not check for a blank tab", task_id=task.task_id, exc_info=True)
                    return None
                no_file = False
                try:
                    no_file = files_known and not _download_open() and not await _new_files(partials_too=True)
                except Exception:
                    LOG.warning("task_v3 could not list the block's files", task_id=task.task_id, exc_info=True)
                fact = blank_tab_fact(shows_nothing)
                return f"{fact} No file was downloaded in this block." if no_file else fact

            if not page_free_validation and start_url_download is None:
                await _save_v3_start_screenshot(browser_state, step, task.task_id, action_places)
            earlier_tab_url = await _v3_earlier_tab_url(
                browser_state,
                task,
                task_block,
                page_free=page_free_validation,
                workflow_owned_recovery=workflow_owned_recovery,
            )
            if pending_load or earlier_tab_url:
                starting_page = replace(
                    starting_page or StartingPage(), pending_load=pending_load, earlier_tab_url=earlier_tab_url
                )

            outcome = await run_task_v3_agent_loop(
                skills=await task_v3_skills(
                    organization_id=task.organization_id,
                    workflow_permanent_id=task.workflow_permanent_id
                    or (context.workflow_permanent_id if context else None),
                    workflow_run_id=task.workflow_run_id,
                    task_id=task.task_id,
                ),
                page_provider=_page_provider,
                llm_route_arm=llm_route_arm,
                # Read through browser_state each time: a recovered browser brings a new context, and the old
                # one's submissions still count.
                intercepted_submissions=submissions_across_contexts(
                    app.AGENT_FUNCTION.task_v3_intercepted_submissions, lambda: browser_state.browser_context
                ),
                new_dialogs=dialogs_across_contexts(
                    dialog_history, lambda: browser_state.browser_context, dialogs_since
                ),
                redact_dialog_text=functools.partial(redact_for_run, task, match_after_escapes=True),
                resolve_typed_text=resolve_typed_text,
                credential_release_guard=release_guard,
                resolve_totp_placeholder=verification_state.resolve_totp_placeholder,
                # Without resolve_typed_text a typed placeholder is never turned into its value.
                credential_totp_usable=resolve_typed_text is not None
                and _task_v3_credential_totp_usable(
                    workflow_run_context, parameters, page_free=page_free_validation, block_type=block_type
                ),
                secret_placeholders=app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(
                    task.workflow_run_id
                )
                if resolve_typed_text is not None and not page_free_validation and block_type != BlockType.EXTRACTION
                else (),
                asks_person=asks_person,
                action_places=action_places,
                page_free=page_free_validation,
                page_fingerprint=_page_fingerprint,
                settle_fingerprint=_settle_fingerprint,
                action_effect_fingerprint=_action_effect_fingerprint,
                page_probe=_page_probe,
                running_captcha_token_requests=_running_captcha_token_requests,
                reload_page=_reload_page,
                restore_page_url=_restore_page_url,
                download_attempts=_download_attempts,
                block_type=block_type,
                has_navigation_goal=bool(task.navigation_goal),
                error_code_mapping=task.error_code_mapping,
                extraction_requested=extraction_requested,
                branch_check=directives.branch_check,
                # Only the customer's own instructions can define what counts as done. Auth and captcha
                # guidance are how-to, and the judge is told an outcome its instructions allow is no
                # contradiction.
                goal_instructions=task.workflow_system_prompt or "",
                goal_check_redactor=(
                    (lambda: _task_v3_goal_check_redactor(task, context))
                    if block_completion_judge is not None or stop_check_criteria is not None
                    else None
                ),
                stop_check_criteria=stop_check_criteria,
                stop_check_criteria_untrusted=bool(
                    presented_fields.keys() & {"complete_criterion", "terminate_criterion"}
                ),
                goal_instructions_untrusted=bool(system_prompt_page_roots),
                goal_sources=audit_goal_sources,
                customer_texts=customer_texts(
                    {**goal_fields, "workflow_system_prompt": task.workflow_system_prompt},
                    {**page_derived_renders, "workflow_system_prompt": system_prompt_render},
                ),
                checks_goal=checks_goal,
                terminate_premise_check=not is_custom_llm_key(llm_caller.original_llm_key),
                # Unfenced across both populations, unlike the settle probe above: that fence exists
                # to keep a RENDERING wait off the bare arm, and this asks a different question. The
                # bare arm is where the measured specimen lives (SKY-14701 is what inheriting a fence
                # whose reason does not apply looks like).
                pending_marker=_pending_marker,
                # The 2026-08-18 scoping decision kept the completed-side settle probe off the
                # bare-task arm. Fenced by its own deferral budget so it does not also disable
                # the failure-evidence gate that shares the sampler (SKY-14598).
                max_settle_deferrals=(
                    DEFAULT_MAX_SETTLE_DEFERRALS if task_block is not None or workflow_owned_recovery else 0
                ),
                llm_caller=llm_caller,
                goal=goal,
                parameters=parameters,
                starting_url=starting_url,
                starting_url_is_current=starting_url_is_current,
                starting_url_from_page=starting_url_is_current and task_block is not None and not task_block.url,
                starting_url_given=task_block is None or bool(task_block.url),
                downloads_dir=get_download_dir(download_id),
                organization_id=organization.organization_id,
                max_action_steps=step_cap,
                max_action_steps_ceiling=workflow_step_ceiling,
                max_turns=max_turns,
                max_tool_calls=max_tool_calls,
                max_tokens=max_tokens,
                step=step,
                should_cancel=_should_cancel,
                on_action_round=_on_action_round,
                on_turn_start=_on_turn_start,
                on_turn_end=_on_turn_end,
                turn_dom=turn_dom,
                on_pre_action=pre_submit_ring.capture if pre_submit_ring is not None else None,
                url_display=pre_submit_url_display,
                on_look_screenshots=functools.partial(_store_look_screenshots, step),
                # A code status the model has moved past is no longer what the run ends on.
                on_page_action=verification_state.page_engaged,
                # An agent step's child and a code block's AI fallback can end without giving their output to anybody.
                on_new_account_password=(
                    None
                    if workflow_owned_recovery or (task_block is not None and task_block._agent_smtp_isolation)
                    else _hand_over_new_account_password
                ),
                extra_tools=auth_tools + captcha_tools + capture_tools,
                extra_system_guidance="\n\n".join(
                    part for part in (auth_guidance, captcha_guidance, workflow_system_guidance) if part
                ),
                download_wait=download_wait,
                download_until=download_until,
                download_baseline=download_baseline_files,
                names_before_rename=names_before_rename,
                uses_cell_downloads=lambda: (
                    browser_state.browser_artifacts.download_binding is DownloadBinding.CELL_SESSION
                ),
                download_tally=lambda: download_tally_for_context(browser_state.browser_context),
                session_downloads=session_downloads,
                download_settle=download_settle,
                held_download_copies=provider_recovery,
                unsaved_downloads=unsaved_downloads,
                untold_downloads=untold_downloads,
                native_download_attempt=native_download_attempt,
                hold_completed_on_landed_file=start_url_download is not None,
                download_tally_before=start_url_download.tally_before if start_url_download is not None else None,
                completion_gate=_completion_gate,
                blank_tab=None if page_free_validation else _blank_tab,
                settle_reload_signal=lambda accept: app.AGENT_FUNCTION.settle_page_reload_signal(
                    task=task, raise_signal=False, accept=accept
                ),
                submission_evidence=lambda: app.AGENT_FUNCTION.page_submission_evidence(task=task),
                take_reload_request=lambda page: _take_page_reload_request(task, page),
                # No cap: the default cap closes the oldest tabs past it.
                open_tabs=lambda: browser_state.list_valid_pages(max_pages=0),
                staged_downloads=staged_downloads,
                deadline_seconds=loop_deadline_seconds,
                initial_navigation_status=(
                    start_url_site_error.status
                    if start_url_site_error is not None and await start_url_site_error.is_current()
                    else None
                ),
                initial_target_document_check=start_url_site_error.is_current if start_url_site_error else None,
                starting_page=starting_page,
                login_identifier_tokens=_login_identifier_tokens,
                swapped_literal_tokens=swapped_literal_tokens,
                login_budget_exempt_tokens=_login_budget_exempt_tokens,
                single_action_block=single_action_block,
                target_action_reserve=target_action_reserve,
                block_completion_judge=block_completion_judge,
                code_typed_values=recovery_code_progress.typed_values if recovery_code_progress else (),
                failed_block_code=recovery_code_progress.code if recovery_code_progress else "",
                anthropic_cache_markers=uses_only_anthropic_models(llm_caller.llm_config),
            )
        finally:
            if native_download_attempt is not None:
                native_download_attempt.end()
            if provider_recovery is not None:
                # A cached browser context outlives the block; a copy its finish did not select is discarded here.
                provider_recovery.close()
            input_dispatch.end_login_pace()
            if context and credential_parameter_key is not None:
                context.active_credential_parameter_key = prev_active_credential_parameter_key
            # A loop that raised never ended its last turn.
            await _finish_v3_turn_step(
                StepStatus.canceled if isinstance(sys.exception(), asyncio.CancelledError) else StepStatus.failed,
                None,
            )
            if turn_dom is not None:
                turn_dom.cancel()
            # Frames are already in memory, so a loop that raised or ran out of budget still
            # persists what it captured; bounded so the unwind of a cancelled run is not held up.
            with contained_effect("task_v3 pre-submit frame persist", task_id=task.task_id):
                async with asyncio.timeout(30):
                    await _persist_pre_submit_frames()
        if (
            settings.TASK_V3_BLOCK_END_DOM
            and not page_free_validation
            and outcome.status != "canceled"
            and get_browser_connection_loss(browser_state) is None
        ):
            await _save_block_end_dom(browser_state, step, task.task_id)
        # The model's own verdict before a completion gate rewrote the status.
        model_verdict = outcome.model_status or outcome.status
        LOG.info(
            "Task V3 loop finished",
            task_id=task.task_id,
            status=outcome.status,
            turns=outcome.turns,
            tool_calls=outcome.tool_calls,
            action_steps=outcome.action_steps,
            block_type=block_type,
            starting_page_status=starting_page.status if starting_page else None,
            starting_page_error=(
                (starting_page.error.nav_error_code or type(starting_page.error).__name__)
                if starting_page and starting_page.error
                else None
            ),
        )
        completion_rejection: str | None = None
        rejection_guard: str | None = None
        if outcome.status == "completed" and get_browser_connection_loss(browser_state) is not None:
            # The gates below fail open on a page that is gone, so a loss after the last action must fail here.
            completion_rejection = f"the run lost its browser connection ({BROWSER_CONNECTION_LOST_ERROR_CODE})"
            rejection_guard = V3_BROWSER_CONNECTION_LOST_REASON_CODE
            LOG.warning("task_v3 completion rejected after a browser connection loss", task_id=task.task_id)
        elif outcome.status == "completed":
            # The deployment gate for a completion the finish tool could not put to it (no headroom left to
            # act on a refusal or a gate error). The loop has returned, so a veto fails.
            gate_page = None
            try:
                gate_page = await browser_state.get_working_page()
                if not outcome.gate_passed and not await app.AGENT_FUNCTION.gate_step_completion(
                    task=task,
                    step=step,
                    task_block=task_block,
                    page=gate_page,
                    browser_state=browser_state,
                ):
                    completion_rejection = "the deployment completion gate rejected it"
                    rejection_guard = COMPLETION_GATE_GUARD
            except CompletionGateTerminationError as termination:
                outcome = replace(outcome, status="terminated", reason=termination.reason, guard=COMPLETION_GATE_GUARD)
            except StepTerminationError as exhausted:
                outcome = replace(outcome, status="failed", reason=exhausted.message or "", guard=COMPLETION_GATE_GUARD)
            except Exception:
                LOG.warning(
                    "task_v3 completion gate errored; accepting completion", task_id=task.task_id, exc_info=True
                )
            if outcome.status != "completed":
                verification_state.last_status = None
            if outcome.status == "terminated":
                LOG.info("task_v3 completion terminated by completion gate", task_id=task.task_id)
            elif outcome.status == "failed":
                LOG.info("task_v3 completion failed by completion gate", task_id=task.task_id)
            elif completion_rejection is not None:
                LOG.info("task_v3 completion vetoed by completion gate", task_id=task.task_id)
        task_status, missing_extraction = _v3_task_status(
            outcome, completion_rejection=completion_rejection, extraction_requested=extraction_requested
        )
        # Persist the terminal decision as the run's last action row — v1's step engine always writes
        # its complete/terminate decision, and this row is the only step detail a click-free
        # validation/extraction block has to show. Written HERE, after the verdict is
        # final: a completion the gate or the extraction check rejects records as the FAILED attempt
        # it was, and a finish the loop rejected mid-run never persists at all. A verdict-less death
        # (budget_exhausted/loop_error) records as a FAILED terminate carrying the outcome reason —
        # those are the runs users most need step details for. Cancellation persists nothing.
        # One lookup for every model-authored string this method persists. Kept out of the branches
        # below because they must agree: a path that skipped it would publish a secret the sibling
        # path redacts.
        run_secrets = _task_v3_run_secret_values(task)
        decision_capture_timed_out = False
        if outcome.status in ("completed", "terminated", "failed", "budget_exhausted", "loop_error"):
            with contained_effect("task_v3 terminal decision persist", task_id=task.task_id):
                decision_reason = outcome.reason or ""
                decision_action_status = ActionStatus.completed
                if outcome.status in ("budget_exhausted", "loop_error"):
                    decision_action_status = ActionStatus.failed
                elif outcome.status == "completed" and (completion_rejection is not None or missing_extraction):
                    decision_action_status = ActionStatus.failed
                    rejection = completion_rejection or "completed with no extracted output for a data-extraction goal"
                    decision_reason = f"{decision_reason} — {rejection}" if decision_reason else rejection
                if run_secrets:
                    decision_reason = redact_secrets_from_text(decision_reason, run_secrets)
                decision_reason = decision_reason[:_TASKV3_REASONING_MAX_CHARS]
                decision_screenshot_id: str | None = None
                if not page_free_validation:
                    decision_shot: bytes | None = None
                    try:
                        # Bounded like the neighboring persists: the verdict-less death paths reach
                        # this on exactly the runs whose page is most likely stuck.
                        async with asyncio.timeout(30):
                            decision_shot = await browser_state.take_post_action_screenshot(scrolling_number=0)
                            decision_screenshot_id = await app.ARTIFACT_MANAGER.create_artifact(
                                step=v3_turn_step or step,
                                artifact_type=ArtifactType.SCREENSHOT_ACTION,
                                data=decision_shot,
                            )
                    except Exception as exc:
                        decision_capture_timed_out = (
                            decision_shot is None
                            and screenshot_failure_outcome(exc, browser_state.engine_selection) == "timeout"
                        )
                        LOG.warning(
                            "task_v3 failed to capture decision screenshot", task_id=task.task_id, exc_info=True
                        )
                decision_action = _taskv3_action_for_tool_call(
                    "finish",
                    {"status": outcome.status, "reason": decision_reason},
                    status=decision_action_status,
                    organization_id=task.organization_id,
                    workflow_run_id=task.workflow_run_id,
                    task_id=task.task_id,
                    # The last turn's step: a verdict is that turn's finish call.
                    step_id=(v3_turn_step or step).step_id,
                    # The decision rides on the LAST consumed billable index (or the block step's own
                    # order 0): a fresh index would read as a new distinct (task, step_order) pair to
                    # the workflow-run step budget, the way v1's complete shares its final step.
                    step_order=max(v3_round_index - 1, 0),
                    action_order=len(v3_persisted_actions),
                    description=f"{TASK_V3_ACTION_DESCRIPTION_PREFIX}finish {outcome.status}",
                    screenshot_artifact_id=decision_screenshot_id,
                )
                v3_persisted_actions.append(decision_action)
                await app.DATABASE.workflow_params.create_action(
                    action=action_for_multi_field_totp_persistence(decision_action)
                )
        completed = task_status == TaskStatus.completed
        if task_status == TaskStatus.canceled:
            step_status = StepStatus.canceled
        elif task_status in (TaskStatus.completed, TaskStatus.terminated):
            # A terminate decision is itself a successful step; only a real error fails the step.
            step_status = StepStatus.completed
        else:
            step_status = StepStatus.failed
        # This one step is the whole run's billing unit: a failure AFTER real page actions must still
        # bill them (post-step billing only meters completed steps), so chargeable work completes the
        # step even when the task fails. Canceled runs stay unbilled, matching the step engine.
        if step_status == StepStatus.failed and outcome.billable_actions:
            step_status = StepStatus.completed
        extracted_information = outcome.extracted_output
        if completed and task.extracted_information_schema is not None and extracted_information is not None:
            # Repair the model's output against the schema (fill missing required fields, drop
            # hallucinated array items), matching the step engine — but only when the output's shape
            # matches the schema's root type. On a mismatch (e.g. a string under an object schema)
            # validate_and_fill replaces it with an all-default stub, which would silently launder a
            # non-conforming extraction into a fake empty success (the very thing the check above
            # refuses); leave a mismatched output raw instead.
            schema = task.extracted_information_schema
            if extraction_shape_matches(extracted_information, schema):
                extracted_information = validate_and_fill_extraction_result(extracted_information, schema)
            else:
                LOG.info(
                    "task_v3 extraction shape mismatch",
                    task_id=task.task_id,
                    schema_type=expected_extraction_root(schema),
                    payload_type=json_type_name(extracted_information),
                )
        if extracted_information is not None and run_secrets:
            # extracted_information is returned product data, not a diagnostic string, so it gets a
            # stricter floor than the reasoning fields: runtime OTP values skip the numeric-length
            # check that workflow secrets get, and a 4-digit code would scrub the "2024" out of a
            # date the customer asked for.
            extraction_secrets = {value for value in run_secrets if clears_numeric_secret_floor(value)}
            # The customer reads a password that the run made here and nowhere else.
            extraction_secrets.difference_update(skyvern_context.new_account_passwords().values())
            if extraction_secrets:
                extracted_information = _redact_extracted_information(extracted_information, extraction_secrets)
        # After the repair above, which drops a key that the schema does not have.
        extracted_information = with_new_account_password(extracted_information, typed_new_passwords)
        # Emit one action-result per billable browser action so the per-step billing hook meters a
        # task_v3 run per action, exactly like the step engine — no billing-model change. (Reuses the
        # _TASKV3_TOOL_ACTION_TYPES map for per-action persistence.)
        billable_action_results: list[tuple[Action, list[ActionResult]]] = [
            (
                Action(
                    action_type=_TASKV3_TOOL_ACTION_TYPES.get(name, ActionType.CLICK),
                    task_id=task.task_id,
                    step_id=step.step_id,
                    description=f"task_v3 {name}",
                ),
                [ActionSuccess()],
            )
            for name in outcome.billable_actions
        ]
        target_site_failure_status = (
            outcome.target_site_failure_status if get_browser_connection_loss(browser_state) is None else None
        )
        if workflow_download_directory is not None and download_baseline_files is None:
            # Without a session baseline, cleanup cannot tell whether this block delivered a file.
            target_site_failure_status = None
        step = await self.update_step(
            step,
            status=step_status,
            is_last=True,
            output=AgentStepOutput(
                action_results=[],
                actions_and_results=billable_action_results,
                **({"target_site_failure_status": target_site_failure_status} if target_site_failure_status else {}),
            ),
        )
        # Meter the run through the same hook the step engine uses (the v3 branch returns before
        # execute_step's own post_step_execution call). Contain any billing error: if it propagated,
        # the caller's `step, task = ...` assignment would never complete and execute_step's generic
        # handler would fail_task a run that actually finished — dropping its extracted_information
        # after credits were already consumed. send_meter_event re-raises on Stripe errors, so this
        # is reachable, not theoretical.
        try:
            await app.AGENT_FUNCTION.post_step_execution(task, step)
        except Exception:
            LOG.warning(
                "task_v3 post-step billing hook failed; run already finalized, not failing it",
                task_id=task.task_id,
                step_id=step.step_id,
                exc_info=True,
            )
        begun_downloads = await session_downloads.read() if session_downloads is not None else []
        failure_reason = _v3_failure_reason(
            outcome,
            task_status=task_status,
            completion_rejection=completion_rejection,
            missing_extraction=missing_extraction,
            run_secrets=run_secrets,
            verification_status=verification_state.last_status,
            session_downloads=begun_downloads,
        )
        cut_download: SessionDownload | None = None
        if (
            task_block is not None
            and task_block.complete_on_download
            and not download_finalized
            # A loop guard or a loop error ended the run for its own reason.
            and outcome.guard is None
            and outcome.status in ("failed", "terminated", "budget_exhausted")
            and (deciding := deciding_downloads(begun_downloads))
            and deciding[0].cut_short
        ):
            with contained_effect("task_v3 cut download check", task_id=task.task_id):
                if not await _unfinalized_file_landed():
                    cut_download = deciding[0]
        if (
            cut_download is not None
            and context is not None
            and app.AGENT_FUNCTION.is_residential_browser_egress(browser_state.browser_context)
        ):
            context.residential_download_interrupted_task_ids.add(task.task_id)
        if verification_state.last_status is not None:
            LOG.info(
                "task_v3 ended on a verification code status",
                last_status=redact_secrets_from_text(verification_state.last_status, run_secrets),
                task_id=task.task_id,
                organization_id=task.organization_id,
                workflow_run_id=task.workflow_run_id,
                task_status=task_status.value,
                polling_spent_seconds=round(verification_state.polling_spent_seconds, 1),
                remaining_seconds=round(verification_state.remaining_budget_seconds, 1),
                values_delivered=verification_state.values_delivered,
            )
        # Only when the reason recorded carries that status: a vetoed completion or a missing extraction failed for
        # its own. Persisted below, and only when the block's own mapping produced no code of its own.
        missing_totp_source = verification_state.last_status == NO_ONE_TIME_CODE_SOURCE and NO_ONE_TIME_CODE_SOURCE in (
            failure_reason or ""
        )
        lost_provider = lost_mailbox_provider(verification_state.last_status)
        if lost_provider and lost_mailbox_provider(failure_reason) != lost_provider:
            lost_provider = None
        if outcome.limit_reached is not None:
            # The typed fact a budget cap tripped this run, independent of whether the model went on
            # to finish on the granted final turn (a completed/failed/terminated verdict) or the loop
            # gave up honestly without one (budget_exhausted).
            LOG.info(
                "task_v3 budget cap tripped",
                task_id=task.task_id,
                cap_trip=outcome.cap_trip,
                final_turn_finished=outcome.status != "budget_exhausted",
            )
            # An action block's one action is its whole job, so its own step cap of 1 cuts nothing short, even
            # after the loop raised that cap for an action that did nothing.
            if (
                task_status == TaskStatus.completed
                and context is not None
                and not (
                    isinstance(task_block, ActionBlock) and step_cap == 1 and outcome.limit_reached.name == "max_steps"
                )
            ):
                context.task_limits_reached[task.task_id] = outcome.limit_reached
        failure_category = _v3_failure_category(
            outcome,
            task_status=task_status,
            rejection_guard=rejection_guard,
            missing_extraction=missing_extraction,
            download_cut_short=cut_download is not None,
        )
        coded_failure = bool(task.error_code_mapping) and task_status in (TaskStatus.failed, TaskStatus.terminated)
        model_answered = outcome.error_code is not None or outcome.error_code_declined
        # A demoted completion is not the model's own failure verdict.
        model_decides = False
        if (
            coded_failure
            and outcome.status in ("failed", "terminated")
            and outcome.guard is None
            and (model_answered or outcome.error_code_required)
        ):
            try:
                model_decides = await app.AGENT_FUNCTION.task_v3_error_code_on_finish(
                    organization_id=task.organization_id
                )
            except Exception:
                LOG.warning("task_v3 error code on finish gate failed", task_id=task.task_id, exc_info=True)
        model_answer_used = model_decides and model_answered
        detector_codes: list[str] | None = None
        # Set only once a write landed: contained_effect and the detector's handler both swallow, and a
        # suppression below must not be claimed on behalf of a code that never reached the column.
        block_code_persisted = False
        if model_answer_used and outcome.error_code:
            with contained_effect("task_v3 model-chosen error code persist", task_id=task.task_id):
                code_reasoning = outcome.reason
                if run_secrets:
                    code_reasoning = redact_secrets_from_text(code_reasoning, run_secrets)
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    errors=[
                        UserDefinedError(
                            error_code=outcome.error_code,
                            reasoning=code_reasoning[:_TASKV3_REASONING_MAX_CHARS],
                            confidence_float=1.0,
                        ).model_dump()
                    ],
                )
                block_code_persisted = True
        elif model_answer_used and outcome.error_code_declined:
            # An explicit "none of these" is the model's judgment, so the page guess must not override it.
            LOG.info("task_v3 user-defined error code declined by the model", task_id=task.task_id)
        elif coded_failure:
            try:
                detected_errors = await detect_user_defined_errors_for_task(
                    task=task,
                    step=step,
                    browser_state=browser_state,
                    failure_reason=failure_reason,
                    # The model can name a code in its reason to rule it out.
                    match_reasoning=not model_decides,
                )
                if detected_errors:
                    # The detector reads the page as well as the failure reason, so a redacted input
                    # does not make its output safe: a secret typed into the form can come back in
                    # its reasoning, and task.errors leaves over the customer webhook.
                    scrubbed_errors = []
                    for error in detected_errors:
                        reasoning = error.reasoning
                        if run_secrets:
                            reasoning = redact_secrets_from_text(reasoning, run_secrets)
                        # Truncate after redacting, like the sibling persists: cutting first can split
                        # a secret into a fragment the redactor no longer matches. The cap is
                        # unconditional because this column appends rather than replaces.
                        reasoning = reasoning[:_TASKV3_REASONING_MAX_CHARS]
                        scrubbed_errors.append(
                            error if reasoning == error.reasoning else error.model_copy(update={"reasoning": reasoning})
                        )
                    detected_errors = scrubbed_errors
                    await app.DATABASE.tasks.update_task(
                        task_id=task.task_id,
                        organization_id=task.organization_id,
                        errors=[error.model_dump() for error in detected_errors],
                    )
                    block_code_persisted = True
                detector_codes = [error.error_code for error in detected_errors]
            except Exception:
                LOG.warning("task_v3 user-defined error detection failed", task_id=task.task_id, exc_info=True)
        if coded_failure:
            # One line per task, so the model's code can be read against the page guess before an org relies on it.
            LOG.info(
                "task_v3 user-defined error code sources",
                task_id=task.task_id,
                task_status=task_status,
                reached_finish=outcome.guard in (None, COMPLETION_GATE_GUARD)
                and model_verdict in ("completed", "failed", "terminated"),
                model_verdict=model_verdict,
                model_error_code=outcome.error_code,
                model_declined=outcome.error_code_declined,
                detector_error_codes=detector_codes,
                model_answer_used=model_answer_used,
            )
        # A fallback for a run that has no code of its own: `errors` appends, and every entry reports
        # error_type USER_DEFINED_ERROR, so a code Skyvern attached itself beside the block's own reads to
        # a caller as a second failure it must route on. The attribution stays in failure_reason and here.
        if missing_totp_source:
            LOG.info(
                "task_v3 attributed to a missing TOTP source",
                task_id=task.task_id,
                task_status=task_status,
                suppressed_by_block_code=block_code_persisted,
            )
        fallback_error: UserDefinedError | SkyvernDefinedError | None = None
        if lost_provider:
            fallback_error = MailboxNeedsReconnectError(lost_provider).to_user_defined_error()
        elif missing_totp_source:
            fallback_error = MissingTOTPSourceError().to_user_defined_error()
        elif cut_download is not None and cut_download.refusal:
            fallback_error = SkyvernDefinedError(
                error_code=BROWSER_DOWNLOAD_FAILED_CODE,
                reasoning=redact_secrets_from_text(cut_download.refusal, run_secrets)[:_TASKV3_REASONING_MAX_CHARS],
            )
        if fallback_error is not None and not block_code_persisted:
            with contained_effect("task_v3 fallback error persist", task_id=task.task_id):
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    errors=[fallback_error.model_dump()],
                )
        need_call_webhook = True
        try:
            task = await self.update_task(
                task,
                status=task_status,
                extracted_information=extracted_information,
                failure_reason=failure_reason,
                failure_category=failure_category,
            )
        except (TaskAlreadyTimeout, TaskAlreadyCanceled) as finalized:
            # A reaper or cancel API finalized the row while the loop was stopping; that terminal
            # status wins — keep it rather than routing this run through the failure path. The cancel
            # API already webhooks synchronously, so suppress the duplicate there (v1 parity on both axes).
            need_call_webhook = not isinstance(finalized, TaskAlreadyCanceled)
            LOG.info(
                "task_v3 task already finalized externally; keeping the existing terminal status",
                task_id=task.task_id,
                attempted_status=task_status,
            )
            refreshed = await app.DATABASE.tasks.get_task(
                task_id=task.task_id, organization_id=organization.organization_id
            )
            if refreshed:
                task = refreshed
        if task_block is not None and workflow_run_context is not None:
            # Record this block's own account and final page for the next block's handoff, now that
            # the task row is finalized (a vetoed "completed", a reaper timeout, or a cancel that won
            # the update race must not hand a success story to the next block). Bounded like the frame
            # persist above so a stalled page or DB read cannot hold up cleanup. Skipped without a run
            # context: both fields are persisted and API-visible, and masking needs the run's secrets.
            with contained_effect("task_v3 block handoff persist", task_id=task.task_id):
                async with asyncio.timeout(30):
                    try:
                        own_block = await app.DATABASE.observer.get_workflow_run_block_by_task_id(
                            task_id=task.task_id, organization_id=organization.organization_id
                        )
                    except NotFoundError:
                        own_block = None
                    if own_block is not None:
                        handoff_page = await _fingerprint_page()
                        raw_final_url = (
                            handoff_page.url if handoff_page is not None and not handoff_page.is_closed() else None
                        )
                        # A login/MFA/OAuth block can leave credentials or server-minted tokens in
                        # userinfo, query, or fragment, and this column is persisted and API-visible:
                        # mask registered secrets, then keep only scheme://host/path.
                        final_url = (
                            sanitize_handoff_url(workflow_run_context.mask_secrets_in_data(raw_final_url))
                            if raw_final_url
                            else None
                        )
                        # Mask BEFORE truncating so a secret straddling the cap cannot survive as a
                        # partial, unmatchable prefix.
                        handoff_reason = task.failure_reason if task.status != TaskStatus.completed else outcome.reason
                        # A completed run leaves failure_reason None, so this branch carries the raw
                        # finish text, and mask_secrets_in_data below covers the static secrets dict
                        # but not the runtime-minted values run_secrets holds.
                        # LoopOutcome is a plain class, so `reason` is unvalidated and a model can
                        # answer with an object. Flatten rather than skip: the mask below covers only
                        # the static workflow secrets, so skipping would publish a runtime value
                        # inside the repr this line is stringified into anyway.
                        if handoff_reason is not None and not isinstance(handoff_reason, str):
                            handoff_reason = str(handoff_reason)
                        if handoff_reason and run_secrets:
                            handoff_reason = redact_secrets_from_text(handoff_reason, run_secrets)
                        finish_reason = (
                            mask_signed_urls_in_text(str(workflow_run_context.mask_secrets_in_data(handoff_reason)))[
                                :MAX_PERSISTED_FINISH_REASON_CHARS
                            ]
                            if handoff_reason
                            # An empty string explicitly clears a stale reason left by an earlier
                            # attempt on the same row (retries reuse the workflow_run_block row).
                            else ""
                        )
                        await app.DATABASE.observer.update_workflow_run_block(
                            workflow_run_block_id=own_block.workflow_run_block_id,
                            organization_id=organization.organization_id,
                            finish_reason=finish_reason,
                            final_url=final_url,
                        )
        # A settle-finalized run must not be finalized again (double rename); otherwise the fallback
        # finalize still has to exclude tool-staged inputs from what counts as a download.
        cleanup_list_files_before: list[str] | None = None
        if not download_finalized and download_baseline_files is not None:
            assert workflow_download_directory is not None  # set alongside download_baseline_files above
            cleanup_list_files_before = [
                *download_baseline_files,
                *(str(workflow_download_directory / name) for name in sorted(staged_downloads)),
            ]
        need_final_screenshot = True
        # The final full-page capture would wait out its whole deadline again on a renderer that just timed out, so
        # only a timed-out short probe of the same browser cleanup reads skips it.
        cleanup_browser_state = _get_browser_state_for_cleanup(task) if decision_capture_timed_out else None
        if cleanup_browser_state is not None and cleanup_browser_state is browser_state:
            probe_started = time.monotonic()
            probe_outcome = "answered"
            try:
                async with asyncio.timeout(5):
                    probe_page = await browser_state.get_working_page()
                    if probe_page is None:
                        probe_outcome = "no_page"
                    else:
                        await SkyvernFrame.take_scrolling_screenshot(
                            page=probe_page,
                            timeout=3000,
                            mode=ScreenshotMode.LITE,
                            scrolling_number=0,
                            engine_selection=browser_state.engine_selection,
                            runtime_context=browser_state.runtime_event_context,
                        )
            except Exception as exc:
                probe_outcome = screenshot_failure_outcome(exc, browser_state.engine_selection)
            need_final_screenshot = probe_outcome != "timeout"
            LOG.info(
                "task_v3 probed the browser after the terminal capture timed out",
                task_id=task.task_id,
                probe_outcome=probe_outcome,
                probe_elapsed_ms=round((time.monotonic() - probe_started) * 1000),
                need_final_screenshot=need_final_screenshot,
            )
        cleaned_task = await self.clean_up_task(
            task=task,
            last_step=step,
            api_key=api_key,
            need_call_webhook=need_call_webhook,
            need_final_screenshot=need_final_screenshot,
            close_browser_on_completion=close_browser_on_completion,
            browser_session_id=browser_session_id,
            download_suffix=task_block.download_suffix if task_block else None,
            list_files_before=cleanup_list_files_before,
            bundle_step_archives=True,
            validate_claimed_type=False,
            download_completion_files=recorded_files,
            target_site_download_baseline=(
                (*(cleanup_list_files_before or download_baseline_files or ()), *outcome.target_site_download_baseline)
                if target_site_failure_status is not None and outcome.target_site_download_baseline is not None
                else None
            ),
        )
        return step, cleaned_task if target_site_failure_status is not None else task

    # Span name intentionally differs from the method: this is the outer wrapper
    # that handles cancellation checks, status updates, retries, and cleanup around
    # the inner step body. "step_orchestration" reads better on the trace dashboard
    # than "execute_step", which was easy to confuse with the inner span below.
    # code.function still carries the qualname for grep.
    @traced(name="skyvern.agent.step_orchestration", role="wrapper")
    async def execute_step(
        self,
        organization: Organization,
        task: Task,
        step: Step,
        api_key: str | None = None,
        close_browser_on_completion: bool = True,
        task_block: BaseTaskBlock | None = None,
        browser_session_id: str | None = None,
        complete_verification: bool = True,
        engine: RunEngine = RunEngine.skyvern_v1,
        workflow_owned_recovery: bool = False,
        recovery_credential_parameter_keys: list[str] | None = None,
        recovery_release_parameter_keys: list[str] | None = None,
        recovery_enforce_vault_sites: bool = True,
        recovery_code_progress: CodeProgressRecord | None = None,
        recovery_capture_publisher: RecoveryCapturePublisher | None = None,
        cua_response: OpenAIResponse | None = None,
        llm_caller: LLMCaller | None = None,
        download_baseline_files: list[str] | None = None,
        pre_resolved_browser_state: BrowserState | None = None,
        start_url_download: StartUrlDownload | None = None,
        start_url_site_error: StartUrlSiteError | None = None,
        runs_task_v3: bool | None = None,
        starting_page: StartingPage | None = None,
        # When the caller already opened the start URL, a `time.monotonic()` from before it did.
        dialogs_since: float | None = None,
    ) -> Tuple[Step, DetailedAgentStepOutput | None, Step | None]:
        if dialogs_since is None:
            dialogs_since = time.monotonic()
        # set the step_id and task_id in the context
        context = skyvern_context.ensure_context()
        context.step_id = step.step_id
        context.step_retry_index = step.retry_index
        context.task_id = task.task_id
        context.computer_use_on_page = task_block is not None and not isinstance(task_block, ComputerUseBlock)
        context.engine = engine
        # Without an address of its own a block starts on the page of the block before, and an agent step's model
        # writes the addresses of the blocks that it runs.
        starts_on_given_url = not workflow_owned_recovery and (
            task_block is None or bool(task_block.url and not task_block._agent_smtp_isolation)
        )
        begin_block(
            context,
            task.task_id,
            BlockType.CODE if workflow_owned_recovery else task_block.block_type if task_block else None,
            task.url,
            given_url=task.url if starts_on_given_url else None,
            label=task_block.label if task_block else None,
        )
        context.navigation_goal = task.navigation_goal
        context.navigation_payload = task.navigation_payload
        if download_baseline_files is None:
            context.download_suffix_applied_files = {}
        context.download_suffix = task_block.download_suffix if task_block else None

        # do not need to do complete verification when it's a CUA task
        # 1. CUA executes only one action step by step -- it's pretty less likely to have a hallucination for completion or forget to return a complete
        # 2. It will significantly slow down CUA tasks
        if engine in CUA_ENGINES:
            complete_verification = False

        close_browser_on_completion = (
            close_browser_on_completion and browser_session_id is None and not task.browser_address
        )

        workflow_run: WorkflowRun | None = None
        if task.workflow_run_id:
            workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                workflow_run_id=task.workflow_run_id,
                organization_id=organization.organization_id,
            )
            if workflow_run and workflow_run.status == WorkflowRunStatus.canceled:
                LOG.info(
                    "Workflow run is canceled, stopping execution inside task",
                    workflow_run_id=workflow_run.workflow_run_id,
                )
                # The parent run tears the browser down without this task's cleanup, so stop its pooled operations here.
                await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
                await self.async_operation_pool.cancel_task(task.task_id)
                step = await self.update_step(
                    step,
                    status=StepStatus.canceled,
                    is_last=True,
                )
                task = await self.update_task(
                    task,
                    status=TaskStatus.canceled,
                )
                context.clear_multi_field_totp_state(task.task_id)
                context.clear_multi_field_totp_rejection(task.task_id)
                return step, None, None

            if workflow_run and workflow_run.status == WorkflowRunStatus.timed_out:
                LOG.info(
                    "Workflow run is timed out, stopping execution inside task",
                    workflow_run_id=workflow_run.workflow_run_id,
                )
                await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
                await self.async_operation_pool.cancel_task(task.task_id)
                step = await self.update_step(
                    step,
                    status=StepStatus.canceled,
                    is_last=True,
                )
                task = await self.update_task(
                    task,
                    status=TaskStatus.timed_out,
                )
                context.clear_multi_field_totp_state(task.task_id)
                context.clear_multi_field_totp_rejection(task.task_id)
                return step, None, None

        refreshed_task = await app.DATABASE.tasks.get_task(
            task_id=task.task_id, organization_id=organization.organization_id
        )
        if refreshed_task:
            task = refreshed_task

        if task.status == TaskStatus.canceled:
            LOG.info(
                "Task is canceled, stopping execution",
                task_id=task.task_id,
            )
            step = await self.update_step(
                step,
                status=StepStatus.canceled,
                is_last=True,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                need_call_webhook=True,
                browser_session_id=browser_session_id,
                close_browser_on_completion=close_browser_on_completion,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=download_baseline_files,
                validate_claimed_type=engine != RunEngine.skyvern_v3,
            )
            return step, None, None

        override_max_steps_per_run = context.max_steps_override or None
        max_steps_per_run = (
            override_max_steps_per_run
            or task.max_steps_per_run
            or organization.max_steps_per_run
            or settings.MAX_STEPS_PER_RUN
        )
        if max_steps_per_run and task.max_steps_per_run != max_steps_per_run:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization.organization_id,
                max_steps_per_run=max_steps_per_run,
            )
        next_step: Step | None = None
        detailed_output: DetailedAgentStepOutput | None = None
        attempt_started_at = await get_download_retry_started_at(
            organization.organization_id, resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
        )
        list_files_before: list[str] = download_baseline_files.copy() if download_baseline_files is not None else []
        browser_state: BrowserState | None = None
        # Set by a handler that ended the task but could not fail the row, so it skipped cleanup;
        # the outer `finally` then runs that cleanup once. It is the handler's own signal rather
        # than an inference from the task row, which cannot distinguish it from the unconditional
        # handlers that clean up on an already-final row too.
        cleanup_skipped_by_handler = False
        # Set before the browser is acquired so a download the task's first navigation starts is covered too.
        download_timeout_context = context
        prev_download_timeout = download_timeout_context.download_timeout
        download_timeout_context.download_timeout = task.download_timeout
        try:
            if download_baseline_files is None and task.workflow_run_id:
                list_files_before = list_files_in_directory(
                    get_path_for_workflow_download_directory(
                        resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
                    ),
                    attempt_started_at=attempt_started_at,
                )
            if task.browser_session_id and download_baseline_files is None:
                browser_session_downloaded_files = await app.STORAGE.list_downloaded_files_in_browser_session(
                    organization_id=organization.organization_id,
                    browser_session_id=task.browser_session_id,
                )
                list_files_before = list_files_before + browser_session_downloaded_files
            # Check some conditions before executing the step, throw an exception if the step can't be executed
            await app.AGENT_FUNCTION.validate_step_execution(task, step)
            if runs_task_v3 is None:
                runs_task_v3 = await _runs_task_v3(
                    task,
                    task_block,
                    engine,
                    run_id=task.workflow_run_id or task.task_id,
                    organization_id=task.organization_id,
                )

            starting_pages: list[StartingPage] = []
            step, browser_state, detailed_output = await self.initialize_execution_state(
                task,
                step,
                workflow_run,
                browser_session_id,
                pre_resolved_browser_state=pre_resolved_browser_state,
                engine=engine,
                # A bare Task V3 task's model is told how its start URL loaded, instead of the step failing on it.
                on_starting_page=starting_pages.append if runs_task_v3 and task_block is None else None,
            )
            if starting_pages:
                starting_page = starting_pages[0]
            if start_url_site_error is None and isinstance(
                evidence := getattr(detailed_output, "start_url_site_error", None), StartUrlSiteError
            ):
                start_url_site_error = evidence
            # Before the engine split, so both engines' reload signals belong to this task's page. Unbound, no
            # page-level request can ask for a reload, so a failure here costs only that.
            with contained_effect("page reload owner bind", task_id=task.task_id):
                await app.AGENT_FUNCTION.bind_page_reload_owner(task=task, browser_state=browser_state)

            # mark step as completed and mark task as completed
            if _is_goto_only(task):
                # most likely a GOTO_URL task block
                page = await browser_state.must_get_working_page()
                current_url = page.url
                if current_url.rstrip("/") != task.url.rstrip("/"):
                    await browser_state.navigate_to_url(page=page, url=task.url)
                step = await self.update_step(
                    step, status=StepStatus.completed, is_last=True, output=AgentStepOutput(action_results=[])
                )
                task = await self.update_task(task, status=TaskStatus.completed)
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    need_call_webhook=True,
                    # A goto-only workflow block never took a final screenshot; the full-page capture costs seconds.
                    need_final_screenshot=task.workflow_run_id is None,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                )
                return step, detailed_output, None

            if isinstance(task_block, ComputerUseBlock) and task_block.runs_computer_use_agent:
                # The whole task runs in the computer use agent's loop; no next step, so neither retry nor recursion
                # re-enters.
                step, task = await execute_computer_use_agent(
                    self,
                    task=task,
                    step=step,
                    max_steps=max_steps_per_run,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                )
                return step, detailed_output, None

            dispatched_as_v3 = engine == RunEngine.skyvern_v3
            if runs_task_v3:
                try:
                    step, task = await self._execute_task_v3(
                        task=task,
                        step=step,
                        browser_state=browser_state,
                        organization=organization,
                        api_key=api_key,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                        task_block=task_block,
                        workflow_owned_recovery=workflow_owned_recovery,
                        recovery_credential_parameter_keys=recovery_credential_parameter_keys,
                        recovery_release_parameter_keys=recovery_release_parameter_keys,
                        recovery_enforce_vault_sites=recovery_enforce_vault_sites,
                        recovery_code_progress=recovery_code_progress,
                        recovery_capture_publisher=recovery_capture_publisher,
                        start_url_download=start_url_download,
                        start_url_site_error=start_url_site_error,
                        starting_page=starting_page,
                        dialogs_since=dialogs_since,
                    )
                finally:
                    # The block's turn steps share its ZIP: one storage PUT per block rather than one per turn.
                    with contained_effect("task_v3 block archive flush", task_id=step.task_id):
                        await app.ARTIFACT_MANAGER.flush_task_step_archives_as_one(step)
                return step, detailed_output, None

            confined = confines_task_credentials_to_saved_sites(task, task_block)
            if workflow_owned_recovery or confined:
                # A recovery on the step engine would hold the block's credential placeholders with
                # run-scoped credential and OTP access, and the step engine has no saved-site check for a
                # confined run's credentials, so either fails instead of falling through.
                await self.fail_task(
                    task,
                    step,
                    "Task V3 is unavailable, and a block whose credentials may be typed only on their saved "
                    "websites does not run on the step engine, which cannot check those websites."
                    if confined
                    else "Task V3 is unavailable, and a workflow-owned recovery does not run on the step engine.",
                    browser_state,
                )
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    download_suffix=task_block.download_suffix if task_block else None,
                    list_files_before=list_files_before,
                )
                return step, detailed_output, None

            if dispatched_as_v3:
                if task.workflow_run_id:
                    # The block row was labeled v3 before dispatch, and script generation skips a run with a
                    # v3 row, so a fallback left labeled v3 would lose a script the run was asked to generate.
                    try:
                        if not await app.DATABASE.observer.set_workflow_run_block_engine_by_task_id(
                            task.task_id, RunEngine.skyvern_v1, organization_id=task.organization_id
                        ):
                            LOG.warning(
                                "No block row matched the step-engine fallback relabel",
                                task_id=task.task_id,
                                workflow_run_id=task.workflow_run_id,
                            )
                    except Exception:
                        LOG.warning(
                            "Could not record the step-engine fallback on the block row",
                            task_id=task.task_id,
                            workflow_run_id=task.workflow_run_id,
                            exc_info=True,
                        )
                # Later steps recurse with this engine; pinning v1 keeps them off the gate and this write. A raised
                # flag read is not cached, so without the pin a later step could re-read it and restart on v3.
                engine = RunEngine.skyvern_v1
                context.engine = engine

            if dispatched_as_v3 and task.workflow_run_id is None:
                # The task_runs row keeps the requested arm; telemetry follows the step engine used below.
                context.engine = RunEngine.skyvern_v1

            if page := await browser_state.get_working_page():
                await self.register_async_operations(organization, task, page)

            if engine == RunEngine.anthropic_cua and not llm_caller:
                # see if the llm_caller is already set in memory
                llm_caller = LLMCallerManager.get_llm_caller(task.task_id)
                if not llm_caller:
                    # if not, create a new llm_caller
                    llm_key = task.llm_key
                    llm_caller = LLMCaller(
                        llm_key=llm_key or settings.ANTHROPIC_CUA_LLM_KEY,
                        screenshot_scaling_enabled=True,
                        use_anthropic_client=True,
                    )

            if engine == RunEngine.ui_tars and not llm_caller:
                # see if the llm_caller is already set in memory
                llm_caller = LLMCallerManager.get_llm_caller(task.task_id)
                if not llm_caller:
                    # create a new UI-TARS llm_caller
                    llm_key = task.llm_key or settings.VOLCENGINE_CUA_LLM_KEY
                    ui_tars_llm_caller = UITarsLLMCaller(llm_key=llm_key, screenshot_scaling_enabled=True)
                    ui_tars_llm_caller.initialize_conversation(task)
                    llm_caller = ui_tars_llm_caller

            # TODO: remove the code after migrating everything to llm callers
            # currently, only anthropic cua and ui_tars tasks use llm_caller
            if engine in [RunEngine.anthropic_cua, RunEngine.ui_tars] and llm_caller:
                LLMCallerManager.set_llm_caller(task.task_id, llm_caller)

            with log_if_stalled(
                "Agent step still running",
                first_after_seconds=STEP_STALL_LOG_FIRST_AFTER_SECONDS,
                repeat_every_seconds=STEP_STALL_LOG_REPEAT_EVERY_SECONDS,
                step_phase="agent_step",
                step_id=step.step_id,
                step_order=step.order,
            ):
                step, detailed_output = await self.agent_step(
                    task,
                    step,
                    browser_state,
                    organization=organization,
                    task_block=task_block,
                    complete_verification=complete_verification,
                    engine=engine,
                    cua_response=cua_response,
                    llm_caller=llm_caller,
                    attempt_started_at=attempt_started_at,
                    list_files_before=list_files_before,
                    start_url_site_error=start_url_site_error if engine not in CUA_ENGINES else None,
                )
            download_failure_status = None
            if isinstance(task_block, FileDownloadBlock) and task_block.complete_on_download and task.workflow_run_id:
                download_failure_status = self._latest_download_failure_status(
                    [step.model_copy(update={"output": detailed_output.to_agent_step_output()})]
                    if detailed_output
                    else [step],
                    attributed_only=True,
                )
            await app.AGENT_FUNCTION.post_step_execution(task, step)
            task = await self.update_task_errors_from_detailed_output(task, detailed_output)  # type: ignore
            # Shadow-only loop-stall observability; never raises, never terminates (see shadow.py).
            await record_fail_fast_shadow(
                task=task,
                step=step,
                organization=organization,
                scraped_page=detailed_output.scraped_page if detailed_output else None,
            )
            retry = False

            # agent_step stopped between actions because the run went away under it. Terminate on the
            # same terms as the step-start check above, before the complete-on-download seam can turn
            # a canceled run into a completed task.
            if step.status == StepStatus.canceled:
                cancellation = detailed_output.run_cancellation if detailed_output else None
                terminal_status = cancellation.task_status if cancellation else TaskStatus.canceled
                canceled_by_workflow_run = bool(cancellation and cancellation.from_workflow_run)
                LOG.info(
                    "Run is no longer active, stopping the task mid-step",
                    task_id=task.task_id,
                    step_order=step.order,
                    terminal_status=terminal_status,
                    canceled_by_workflow_run=canceled_by_workflow_run,
                )
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                # The poll already settled this stop; a failed read or write (or a row already final) must not
                # reach the catch-all, which would fail the task and run cleanup the parent run owns.
                if canceled_by_workflow_run:
                    await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
                    await self.async_operation_pool.cancel_task(task.task_id)
                    try:
                        task = await self.update_task(task, status=terminal_status)
                    except Exception:
                        LOG.warning("Could not record the stopped task's status", task_id=task.task_id, exc_info=True)
                context.clear_multi_field_totp_state(task.task_id)
                context.clear_multi_field_totp_rejection(task.task_id)
                # A canceled parent run owns the teardown for every task under it, exactly as in the
                # step-start branch; only a task canceled on its own cleans itself up here.
                if not canceled_by_workflow_run:
                    await self.clean_up_task(
                        task=task,
                        last_step=step,
                        api_key=api_key,
                        need_call_webhook=True,
                        browser_session_id=browser_session_id,
                        close_browser_on_completion=close_browser_on_completion,
                        download_suffix=task_block.download_suffix if task_block else None,
                        list_files_before=list_files_before,
                    )
                return step, detailed_output, None

            if task_block and task_block.complete_on_download and task.workflow_run_id:
                await self._wait_for_in_flight_downloads(
                    task, task_block, organization.organization_id, attempt_started_at=attempt_started_at
                )

                rejected_downloads: list[str] = []
                recorded_downloads: list[str] = []
                files_to_rename = await self._finalize_downloaded_files_for_task(
                    task,
                    organization_id=organization.organization_id,
                    download_suffix=task_block.download_suffix,
                    list_files_before=list_files_before,
                    randomize_if_missing=True,
                    attempt_started_at=attempt_started_at,
                    recorded_into=recorded_downloads,
                    rejected_into=rejected_downloads,
                )
                if files_to_rename or rejected_downloads:
                    if files_to_rename:
                        LOG.info(
                            "Task marked as completed due to download",
                            task_id=task.task_id,
                            num_files_before=len(list_files_before),
                            num_files_after=len(list_files_before) + len(files_to_rename),
                            new_files=files_to_rename,
                        )
                        # The download is durably credited now; close the popup(s) the download action
                        # opened so the next task does not select one as its working page.
                        await self._close_credited_download_popups(task, browser_state)
                    last_step = await self.update_step(step, is_last=True)
                    await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                    # Skip per-step video sync: clean_up_task performs the authoritative final upload.
                    # Do not pass download finalization inputs into cleanup here:
                    # the early complete_on_download path already finalized files
                    # against the pre-step baseline and cleanup must not do it again.
                    await self.clean_up_task(
                        task=task,
                        last_step=last_step,
                        api_key=api_key,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                        download_completion_pending=True,
                        completion_extracted_information=task.extracted_information,
                        download_rejections=rejected_downloads,
                        download_completion_files=recorded_downloads,
                    )
                    return last_step, detailed_output, None

                # No durable credit at this step's complete-on-download seam: release a
                # dispatched-then-failed action's deferred reservations now, before the retry scrape,
                # so generic blank-page recovery becomes eligible again. A no-op when nothing was
                # deferred or when credit already consumed the registries.
                release_context = skyvern_context.current()
                if release_context is not None:
                    release_context.apply_pending_download_reservation_release(task.task_id)

            if (
                isinstance(task_block, FileDownloadBlock)
                and task_block.complete_on_download
                and task.workflow_run_id
                and download_failure_status is not None
                and 500 <= download_failure_status < 600
            ):
                failure_reason = (
                    f"The site's main or targeted frame returned HTTP {download_failure_status} "
                    "during the download action."
                )
                step = await self.update_step(step, is_last=True)
                is_task_marked_as_failed = await self.fail_task(task, step, failure_reason, browser_state)
                if is_task_marked_as_failed:
                    await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                    await self.clean_up_task(
                        task=task,
                        last_step=step,
                        api_key=api_key,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                        download_suffix=task_block.download_suffix,
                        list_files_before=list_files_before,
                    )
                else:
                    LOG.warning("Task isn't marked as failed after a download HTTP failure. NOT clean up the task")
                    cleanup_skipped_by_handler = True
                return step, detailed_output, None

            # If the step failed, mark the step as failed and retry
            if step.status == StepStatus.failed:
                maybe_next_step = await self.handle_failed_step(organization, task, step)
                # Flush after handle_failed_step (no verification runs for failed steps).
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                # If there is no next step, it means that the task has failed
                if maybe_next_step:
                    # Only sync on retry; clean_up_task handles the final upload on terminal paths.
                    await self._sync_video_artifact_after_step(task, browser_state)
                    next_step = maybe_next_step
                    retry = True
                else:
                    await self.clean_up_task(
                        task=task,
                        last_step=step,
                        api_key=api_key,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                        download_suffix=task_block.download_suffix if task_block else None,
                        list_files_before=list_files_before,
                    )
                    return step, detailed_output, None
            elif step.status == StepStatus.completed:
                # TODO (kerem): keep the task object uptodate at all times so that clean_up_task can just use it
                with log_if_stalled(
                    "Agent step still running",
                    first_after_seconds=STEP_STALL_LOG_FIRST_AFTER_SECONDS,
                    repeat_every_seconds=STEP_STALL_LOG_REPEAT_EVERY_SECONDS,
                    step_phase="handle_completed_step",
                    step_id=step.step_id,
                    step_order=step.order,
                ):
                    (
                        is_task_completed,
                        maybe_last_step,
                        maybe_next_step,
                    ) = await self.handle_completed_step(
                        organization=organization,
                        task=task,
                        step=step,
                        page=await browser_state.get_working_page(),
                        task_block=task_block,
                        browser_state=browser_state,
                        scraped_page=detailed_output.scraped_page if detailed_output else None,
                        engine=engine,
                        complete_verification=complete_verification,
                    )
                # Flush here (after handle_completed_step) so that verification LLM artifacts
                # from check_user_goal_complete/complete_verify are included in the same
                # step archive as the rest of the step data.
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                if is_task_completed is not None and maybe_last_step:
                    last_step = maybe_last_step
                    # Skip per-step video sync: clean_up_task performs the authoritative final upload.
                    await self.clean_up_task(
                        task=task,
                        last_step=last_step,
                        api_key=api_key,
                        close_browser_on_completion=close_browser_on_completion,
                        browser_session_id=browser_session_id,
                        download_suffix=task_block.download_suffix if task_block else None,
                        list_files_before=list_files_before,
                        download_completion_pending=bool(
                            is_task_completed
                            and task_block
                            and task_block.complete_on_download
                            and task.workflow_run_id
                        ),
                        completion_extracted_information=task.extracted_information,
                    )
                    return last_step, detailed_output, None
                elif maybe_next_step:
                    # Only sync when continuing to the next step; clean_up_task handles terminal paths.
                    await self._sync_video_artifact_after_step(task, browser_state)
                    next_step = maybe_next_step
                    retry = False
                else:
                    LOG.error(
                        "Step completed but task is not completed and next step is not created.",
                        is_task_completed=is_task_completed,
                        maybe_last_step=maybe_last_step,
                        maybe_next_step=maybe_next_step,
                    )
            else:
                LOG.error(
                    "Unexpected step status after agent_step",
                    step_status=step.status,
                )
                # Flush for unexpected step status to release any buffered data.
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
                await self._sync_video_artifact_after_step(task, browser_state)

            cua_response_param = detailed_output.cua_response if detailed_output else None
            if not cua_response_param and cua_response:
                cua_response_param = cua_response

            # Forward the initial download baseline into recursive execute_step calls so
            # files downloaded on this step are still seen as "new" by cleanup on a later step.
            # Any additional recursive execute_step call site must preserve this kwarg.
            if retry and next_step:
                # This step's scraped_page has already been consumed above; drop the only
                # remaining reference so it is not pinned on the stack for the whole recursion.
                if detailed_output is not None:
                    detailed_output.scraped_page = None
                return await self.execute_step(
                    organization,
                    task,
                    next_step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    task_block=task_block,
                    complete_verification=complete_verification,
                    engine=engine,
                    workflow_owned_recovery=workflow_owned_recovery,
                    recovery_credential_parameter_keys=recovery_credential_parameter_keys,
                    recovery_release_parameter_keys=recovery_release_parameter_keys,
                    recovery_enforce_vault_sites=recovery_enforce_vault_sites,
                    cua_response=cua_response_param,
                    llm_caller=llm_caller,
                    download_baseline_files=list_files_before,
                    start_url_site_error=start_url_site_error,
                )
            elif settings.execute_all_steps() and next_step:
                if detailed_output is not None:
                    detailed_output.scraped_page = None
                return await self.execute_step(
                    organization,
                    task,
                    next_step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    task_block=task_block,
                    complete_verification=complete_verification,
                    engine=engine,
                    workflow_owned_recovery=workflow_owned_recovery,
                    recovery_credential_parameter_keys=recovery_credential_parameter_keys,
                    recovery_release_parameter_keys=recovery_release_parameter_keys,
                    recovery_enforce_vault_sites=recovery_enforce_vault_sites,
                    cua_response=cua_response_param,
                    llm_caller=llm_caller,
                    download_baseline_files=list_files_before,
                    start_url_site_error=start_url_site_error,
                )
            else:
                LOG.info(
                    "Step executed but continuous execution is disabled.",
                    is_cloud_env=settings.is_cloud_environment(),
                    execute_all_steps=settings.execute_all_steps(),
                    next_step_id=next_step.step_id if next_step else None,
                )

            return step, detailed_output, next_step
        # TODO (kerem): Let's add other exceptions that we know about here as custom exceptions as well
        except CancelledError:
            context.clear_multi_field_totp_state(task.task_id)
            await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
            # A cancelled step never reaches clean_up_task, where its pooled operations are otherwise stopped.
            with contained_effect("pooled async operation cancellation", task_id=task.task_id):
                await self.async_operation_pool.cancel_task(task.task_id)
            raise
        except StepUnableToExecuteError:
            LOG.exception("Step cannot be executed. Task execution stopped")
            raise
        except TaskAlreadyTimeout:
            LOG.warning("Task is timed out, stopping execution")
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except CompletionGateTerminationError as e:
            run_secrets = _task_v3_run_secret_values(task)
            reason = redact_secrets_from_text(e.reason, run_secrets)
            LOG.info("Completion gate terminated the task", task_id=task.task_id, failure_reason=reason)
            # The raise skipped the flush after handle_completed_step, which holds this step's verification artifacts.
            with contained_effect("completion gate termination archive flush", task_id=task.task_id):
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
            last_step = step
            updated_task: Task | None = None
            with contained_effect("completion gate termination last-step write", task_id=task.task_id):
                last_step = await self.update_step(step, is_last=True)
            try:
                updated_task = await self.update_task(
                    task,
                    status=TaskStatus.terminated,
                    failure_reason=reason,
                    failure_category=app.AGENT_FUNCTION.classify_failure(reason, status=TaskStatus.terminated),
                )
            except (TaskAlreadyCanceled, TaskAlreadyTimeout, InvalidTaskStatusTransition, ValueError):
                LOG.warning("Task isn't marked as terminated, after completion gate termination. NOT clean up the task")
                cleanup_skipped_by_handler = True
                return step, detailed_output, None
            except Exception:
                # Like fail_task: a failed status write must not skip the cleanup below.
                LOG.exception("Failed to mark the task terminated after completion gate termination")
            if updated_task is not None and task.error_code_mapping:
                await self._record_user_defined_errors(
                    task, last_step, browser_state, updated_task.failure_reason, run_secrets
                )
            await self.clean_up_task(
                task=task,
                last_step=last_step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return last_step, detailed_output, None
        except StepTerminationError as e:
            LOG.warning(
                "Step cannot be executed, marking task as failed",
                exc_info=True,
            )
            is_task_marked_as_failed = await self.fail_task(task, step, e.message, browser_state, exception=e)
            if is_task_marked_as_failed:
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    download_suffix=task_block.download_suffix if task_block else None,
                    list_files_before=list_files_before,
                )
            else:
                LOG.warning("Task isn't marked as failed, after step termination. NOT clean up the task")
                cleanup_skipped_by_handler = True
            return step, detailed_output, None
        except FailedToSendWebhook:
            LOG.exception(
                "Failed to send webhook",
                task_id=task.task_id,
                step_id=step.step_id,
            )
            return step, detailed_output, next_step
        except FailedToNavigateToUrl as e:
            # Fail the task if we can't navigate to the URL and send the response. Who owns the
            # failure is decided downstream from the driver's code, not from this text: Skyvern's
            # own egress can fail here too.
            if e.nav_error_code:
                nav_context = skyvern_context.current()
                if nav_context is not None:
                    nav_context.task_nav_error_codes[task.task_id] = e.nav_error_code
            LOG.warning(
                "Failed to navigate to URL, marking task as failed, and sending webhook response",
                url=e.url,
                exc_info=True,
            )
            failure_reason = f"Failed to navigate to URL. URL:{e.url}, Error:{e.error_message}"
            is_task_marked_as_failed = await self.fail_task(task, step, failure_reason, browser_state, exception=e)
            if is_task_marked_as_failed:
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    need_final_screenshot=False,
                    browser_session_id=browser_session_id,
                    download_suffix=task_block.download_suffix if task_block else None,
                    list_files_before=list_files_before,
                )
            else:
                LOG.warning("Task isn't marked as failed, after navigation failure. NOT clean up the task")
                cleanup_skipped_by_handler = True
            return step, detailed_output, next_step
        except TaskAlreadyCanceled:
            LOG.info(
                "Task is already canceled, stopping execution",
                task_id=task.task_id,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                need_call_webhook=False,
                browser_session_id=browser_session_id,
                close_browser_on_completion=close_browser_on_completion,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except InvalidTaskStatusTransition:
            LOG.warning("Invalid task status transition")
            # TODO: shall we send task response here?
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                need_call_webhook=False,
                browser_session_id=browser_session_id,
                close_browser_on_completion=close_browser_on_completion,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except (UnsupportedActionType, UnsupportedTaskType, FailedToParseActionInstruction) as e:
            LOG.warning(
                "unsupported task type or action type, marking the task as failed",
                step_order=step.order,
                step_retry=step.retry_index,
            )
            await self.fail_task(task, step, e.message, browser_state, exception=e)
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                need_call_webhook=False,
                browser_session_id=browser_session_id,
                close_browser_on_completion=close_browser_on_completion,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except ScrapingFailed as sfe:
            LOG.warning(
                "Scraping failed, marking the task as failed",
                exc_info=True,
            )

            await self.fail_task(
                task,
                step,
                sfe.reason
                or "Skyvern failed to load the website. The page may have navigated unexpectedly or become unresponsive during analysis.",
                browser_state,
                exception=sfe,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except MissingBrowserStatePage as e:
            LOG.warning("Missing browser state page, marking the task as failed")
            await self.fail_task(
                task,
                step,
                await lost_external_browser_reason(task.organization_id, browser_session_id, browser_state)
                or run_browser_connection_lost_reason(task, browser_state)
                or get_user_facing_exception_message(e),
                browser_state,
                exception=e,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except BrowserSessionDegraded as e:
            LOG.warning("Browser session stopped responding mid-run, marking the task as failed")
            await self.fail_task(
                task,
                step,
                "The browser stopped responding to Skyvern's commands and did not recover. Retrying in that browser will likely fail the same way. A new run gets a fresh browser, unless it uses an existing session or connects to your own browser.",
                browser_state,
                exception=e,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except ScreenshotTargetClosed as e:
            LOG.warning("Browser target closed mid-run, marking the task as failed")
            await self.fail_task(
                task,
                step,
                "The browser page closed while Skyvern was working on it. This can happen when the site, the browser, or the run itself closes the page mid-run.",
                browser_state,
                exception=e,
            )
            await self.clean_up_task(
                task=task,
                last_step=step,
                api_key=api_key,
                close_browser_on_completion=close_browser_on_completion,
                browser_session_id=browser_session_id,
                download_suffix=task_block.download_suffix if task_block else None,
                list_files_before=list_files_before,
            )
            return step, detailed_output, None
        except (
            UnknownErrorWhileCreatingBrowserContext,
            BrowserSessionAlreadyOccupiedError,
            BrowserSessionClosed,
            BrowserSessionOwnershipConflict,
            BrowserTargetClosedError,
            ExternalBrowserUnavailable,
        ) as e:
            # UnknownErrorWhileCreatingBrowserContext wraps *any* exception raised during
            # browser-context creation (BrowserFactory.create_browser_context's `except
            # BaseException`), so unlike its three siblings above it isn't inherently a known
            # condition. Only mute it when the wrapped cause is itself one of Skyvern's own
            # named exceptions (e.g. a proxy-capacity error) -- an unrecognized cause (a raw
            # AttributeError/TypeError from a real bug) stays on the paging path.
            if isinstance(e, UnknownErrorWhileCreatingBrowserContext) and not isinstance(e.__cause__, SkyvernException):
                LOG.exception("Got an unexpected exception in step, marking task as failed")
            else:
                LOG.warning("Recognized browser/session failure, marking the task as failed", exc_info=True)

            failure_reason = get_user_facing_exception_message(e)
            if isinstance(e, (BrowserTargetClosedError, ExternalBrowserUnavailable)):
                failure_reason = (
                    await lost_external_browser_reason(task.organization_id, browser_session_id, browser_state)
                    or failure_reason
                )

            is_task_marked_as_failed = await self.fail_task(task, step, failure_reason, browser_state, exception=e)
            if is_task_marked_as_failed:
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    download_suffix=task_block.download_suffix if task_block else None,
                    list_files_before=list_files_before,
                )
            else:
                LOG.warning("Task isn't marked as failed, after browser/session failure. NOT clean up the task")
                cleanup_skipped_by_handler = True
            return step, detailed_output, None
        except Exception as e:
            LOG.exception("Got an unexpected exception in step, marking task as failed")

            failure_reason = get_user_facing_exception_message(e)

            is_task_marked_as_failed = await self.fail_task(task, step, failure_reason, browser_state, exception=e)
            if is_task_marked_as_failed:
                await self.clean_up_task(
                    task=task,
                    last_step=step,
                    api_key=api_key,
                    close_browser_on_completion=close_browser_on_completion,
                    browser_session_id=browser_session_id,
                    download_suffix=task_block.download_suffix if task_block else None,
                    list_files_before=list_files_before,
                )
            else:
                LOG.warning("Task isn't marked as failed, after unexpected exception. NOT clean up the task")
                cleanup_skipped_by_handler = True
            return step, detailed_output, None
        finally:
            context = skyvern_context.ensure_context()
            # Placed after the handlers so `fail_task` has already read the live browser and before
            # the context is cleared; `contained_effect` keeps an ordinary failure here from turning
            # the handler's return into a raise, while a cancellation still propagates.
            # It recovers the download half only, so its kwargs are pinned to that scope rather than
            # inherited from the handler that skipped this cleanup.
            try:
                if cleanup_skipped_by_handler:
                    await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
                if cleanup_skipped_by_handler and not context.cleanup_downloads_recorded(task.task_id):
                    with contained_effect("skipped task cleanup recovery", task_id=task.task_id):
                        LOG.warning(
                            "Task cleanup was skipped by its exception handler; running it once here",
                            task_id=task.task_id,
                        )
                        await self.clean_up_task(
                            task=task,
                            last_step=step,
                            api_key=api_key,
                            need_call_webhook=False,
                            need_final_screenshot=False,
                            close_browser_on_completion=close_browser_on_completion,
                            browser_session_id=browser_session_id,
                            download_suffix=None,
                        )
            finally:
                # A cancellation during the recovery's await propagates by design, so the reset runs
                # in its own `finally` to keep the context from outliving the task it describes.
                context.step_id = None
                context.task_id = None
                context.navigation_goal = None
                context.navigation_payload = None
                download_timeout_context.download_timeout = prev_download_timeout

    @staticmethod
    def _latest_download_failure_status(steps: list[Step], *, attributed_only: bool = False) -> int | None:
        """The failure status carried by the run's latest download-intent action, folded across steps.

        Walks every persisted step with output in execution order, and every action within a step in
        order. A download-intent action is one whose result recorded a download outcome
        (``download_triggered`` set) or a diagnostic failure status. Each later download-intent action
        supersedes earlier evidence: a later action that actually saved a file (non-empty
        ``downloaded_files``), or a later download that received no file and observed no status, clears
        an earlier status. With ``attributed_only``, only a Document 5xx from the main or action-target
        frame is returned; passive observations remain available for diagnostic enrichment. A triggered-but-empty
        or aborted action that carries a status keeps it — ``download_triggered=True`` alone is only a
        credited signal, not proof a file was saved. Ordinary non-download actions never clear it. Returns
        the surviving status, or None.
        """
        latest_status: int | None = None
        for step in steps:
            output = step.output
            if output is None or not output.actions_and_results:
                continue
            for _action, results in output.actions_and_results:
                is_download_intent = any(
                    result.download_triggered is not None or result.download_failure_status is not None
                    for result in results
                )
                if not is_download_intent:
                    continue
                if any(result.downloaded_files for result in results):
                    latest_status = None
                    continue
                status_attr = "attributed_download_failure_status" if attributed_only else "download_failure_status"
                latest_status = next(
                    (status for result in reversed(results) if (status := getattr(result, status_attr, None))),
                    None,
                )
        return latest_status

    @staticmethod
    def _latest_unsolved_captcha(steps: list[Step]) -> str | None:
        """The captcha-solve failure the run was still stuck on, read from its last two steps that ran actions.

        Two steps cover a failed captcha step and the retry after it. A later successful solve clears it, as does a
        later success of the same action on the same element: an input-setup captcha guard reports its solve as an
        abort of that input.
        """
        acted = [step.output.actions_and_results for step in steps if step.output and step.output.actions_and_results]
        later_successful_targets: set[tuple[ActionType, str | None]] = set()
        for actions_and_results in reversed(acted[-2:]):
            for action, results in reversed(actions_and_results):
                target = (action.action_type, action.element_id)
                for result in reversed(results):
                    if result.success:
                        later_successful_targets.add(target)
                    elif is_captcha_solve_failure(result.exception_type):
                        solved_later = target in later_successful_targets or any(
                            action_type == ActionType.SOLVE_CAPTCHA for action_type, _ in later_successful_targets
                        )
                        return None if solved_later else result.exception_type
        return None

    async def _unsolved_captcha_exception(self, task: Task) -> str | None:
        try:
            steps = await app.DATABASE.tasks.get_task_steps(task_id=task.task_id, organization_id=task.organization_id)
            return self._latest_unsolved_captcha(steps)
        except Exception:
            LOG.warning("Failed to read steps for captcha evidence", task_id=task.task_id, exc_info=True)
            return None

    @staticmethod
    def _terminal_target_site_evidence(
        steps: list[Step], *, revoked_action: tuple[str, int] | None = None
    ) -> tuple[int, list[str] | None] | None:
        startup: AgentStepOutput | None = None
        revoked_actions: set[tuple[str, int] | None] = set()
        if revoked_action is not None:
            revoked_actions.add(revoked_action)
        for step in reversed(steps):
            if step.created_by == TASK_V3_TURN_STEP_CREATED_BY:
                continue
            if step.status not in (StepStatus.completed, StepStatus.failed):
                continue
            if (output := step.output) is not None:
                if output.blocks_target_site_error():
                    return None
                if (
                    "target_site_failure_status" in output.model_fields_set
                    and output.target_site_failure_status is None
                ):
                    revoked_actions.add(output.target_site_action)
                effect = output.last_browser_action()
                if (status := output.observed_target_site_failure()) and 500 <= status < 600:
                    if (output.target_site_action is not None and output.target_site_action in revoked_actions) or (
                        None in revoked_actions and effect is not None and effect[0].action_type == ActionType.GOTO_URL
                    ):
                        return None
                    return status, output.target_site_download_baseline
                if effect is not None:
                    return None
                # An explicit null revokes older startup evidence while leaving action evidence eligible.
                if startup is None and "start_url_site_failure_status" in output.model_fields_set:
                    startup = output
            elif step.status == StepStatus.failed:
                return None
        if startup and (status := startup.start_url_site_failure_status) and 500 <= status < 600:
            return status, None
        return None

    async def _record_target_site_error(
        self,
        task: Task,
        *,
        download_baseline: Collection[str] | None = None,
        registered_names: set[str] | None = None,
        materialized_sources: dict[str, str] | None = None,
        browser_state: BrowserState | None = None,
    ) -> Task:
        failed = task.status in (TaskStatus.failed, TaskStatus.terminated)
        if not failed or not task.organization_id or task.finished_at is None:
            return task
        try:
            steps = await app.DATABASE.tasks.get_task_steps(task_id=task.task_id, organization_id=task.organization_id)
            revoked_action = None
            if isinstance(browser_state, RealBrowserState):
                revoked_action = browser_state.revoked_site_action(task.task_id, task.started_at)
            terminal_evidence = self._terminal_target_site_evidence(steps, revoked_action=revoked_action)
            if terminal_evidence is None:
                return task
            status, action_baseline = terminal_evidence
            if task.workflow_run_id is None or download_baseline is not None or action_baseline is not None:
                run_id = (
                    resolve_run_download_id(skyvern_context.current(), fallback_run_id=task.workflow_run_id)
                    if task.workflow_run_id
                    else task.task_id
                )
                if run_id is None:
                    return task
                async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                    attempt_started_at = await get_download_retry_started_at(task.organization_id, run_id)
                    if task.workflow_run_id is None and attempt_started_at is None:
                        attempt_started_at = task.started_at
                    files = list_files_in_directory(
                        get_path_for_workflow_download_directory(run_id), attempt_started_at=attempt_started_at
                    )
                    session_artifacts: dict[str, Artifact] = {}
                    if task.browser_session_id:
                        session_files, session_artifacts = await scope_session_downloads(
                            organization_id=task.organization_id,
                            browser_session_id=task.browser_session_id,
                            run_id=run_id,
                            attempt_started_at=attempt_started_at,
                            storage=app.STORAGE,
                        )
                        files.extend(session_files)
                    baseline = {normalize_download_identity(path) for path in download_baseline or ()}
                    action_identities = set(action_baseline or ())
                    sources = materialized_sources or {}
                    new_files = set()
                    for path in files:
                        if path.endswith(BROWSER_DOWNLOADING_SUFFIX):
                            continue
                        identities = download_identities(path, sources.get(path))
                        if identities.isdisjoint(baseline) and action_identities.isdisjoint(
                            map(self._download_identity_digest, identities)
                        ):
                            new_files.add(path)
                    if new_files.intersection(session_artifacts):
                        return task
                    if new_files:
                        if registered_names is None:
                            artifacts = await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
                                run_id=run_id, organization_id=task.organization_id, artifact_type=ArtifactType.DOWNLOAD
                            )
                            registered_names = {
                                Path(parse_uri_to_path(uri) if uri.startswith("file://") else uri).name
                                for artifact in artifacts
                                if (uri := artifact.uri)
                            }
                        if registered_names.intersection(Path(path).name for path in new_files):
                            return task
            evidence = f"The target page returned HTTP {status} during the action."
            error = TargetSiteError(reasoning=f"{TARGET_SITE_ERROR_TITLE} {evidence} {TARGET_SITE_ERROR_NEXT_STEP}")

            def compose_reason(stored_reason: str | None) -> str:
                reason = stored_reason or TARGET_SITE_ERROR_TITLE
                if not re.search(rf"\bHTTP(?: status(?: code)?)?\s+{status}\b", reason, re.IGNORECASE):
                    reason = f"{reason} {evidence}"
                if TARGET_SITE_ERROR_NEXT_STEP not in reason:
                    reason = f"{reason} {TARGET_SITE_ERROR_NEXT_STEP}"
                return reason

            updated = await app.DATABASE.tasks.set_final_failure_diagnostic(
                task.task_id,
                task.organization_id,
                task.finished_at,
                system_errors=[error.model_dump()],
                compose_failure_reason=compose_reason,
            )
            return updated or task
        except Exception:
            LOG.warning("Failed to record target site error", task_id=task.task_id, exc_info=True)
            return task

    async def _enrich_failure_reason_with_download_status(self, task: Task, reason: str) -> str:
        """Append terminal download evidence without changing the original reason or its classification."""
        try:
            steps = await app.DATABASE.tasks.get_task_steps(task_id=task.task_id, organization_id=task.organization_id)
            status = self._latest_download_failure_status(steps)
            if (
                status is not None
                and self._terminal_target_site_evidence(steps) is None
                and not re.search(rf"\bHTTP(?: status(?: code)?)?\s+{status}\b", reason, re.IGNORECASE)
            ):
                sentence = (
                    f"An HTTP request made during the download action returned HTTP {status}, and no file was received."
                )
                reason = f"{reason} {sentence}"
            context = skyvern_context.current()
            if (
                context is None
                or context.task_id != task.task_id
                or context.workflow_run_id != task.workflow_run_id
                or context.organization_id != task.organization_id
                or task.task_id not in context.residential_download_interrupted_task_ids
                or task.task_id in context.download_completed_task_ids
                or task.proxy_location == ProxyLocation.RESIDENTIAL_ISP
                or task.status in (TaskStatus.completed, TaskStatus.canceled, TaskStatus.timed_out)
                or any(
                    result.downloaded_files
                    for step in steps
                    if step.output and step.output.actions_and_results
                    for _action, results in step.output.actions_and_results
                    for result in results
                )
            ):
                return reason
            advice = "Try using an ISP proxy."
            return reason if advice in reason else f"{reason} {advice}"
        except Exception:
            LOG.warning(
                "Failed to enrich failure reason with download status",
                task_id=task.task_id,
                exc_info=True,
            )
            return reason

    async def _record_user_defined_errors(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState | None,
        failure_reason: str | None,
        run_secrets: Collection[str],
    ) -> None:
        LOG.info(
            "Task has error_code_mapping, attempting to detect user-defined errors",
            task_id=task.task_id,
            step_id=step.step_id,
            error_code_mapping=task.error_code_mapping,
        )

        try:
            detected_errors = await detect_user_defined_errors_for_task(
                task=task,
                step=step,
                browser_state=browser_state,
                failure_reason=failure_reason,
            )

            # Update task errors if any were detected
            # Only pass new errors — update_task() appends to existing errors
            if detected_errors:
                # The detector reads the page too, so redacting its input is not enough: a
                # secret typed into the form can come back in its reasoning.
                if run_secrets:
                    detected_errors = [
                        error.model_copy(update={"reasoning": redact_secrets_from_text(error.reasoning, run_secrets)})
                        for error in detected_errors
                    ]
                new_errors = [error.model_dump() for error in detected_errors]
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    errors=new_errors,
                )
                LOG.info(
                    "Updated task with detected user-defined errors",
                    task_id=task.task_id,
                    error_codes=[e.error_code for e in detected_errors],
                )
        except Exception:
            LOG.exception(
                "Failed to detect or store user-defined errors during task failure",
                task_id=task.task_id,
            )

    async def fail_task(
        self,
        task: Task,
        step: Step | None,
        reason: str | None,
        browser_state: BrowserState | None = None,
        exception: Exception | None = None,
    ) -> bool:
        try:
            if step is not None and step.status != StepStatus.completed:
                # This is the single durable failed-step write. When the step is still non-terminal,
                # it also owns persisting step.output -- any same-step download evidence stamped at the
                # known-exception re-raise -- so the update_task fold below reads it back from the db.
                owns_output = step.status in (StepStatus.created, StepStatus.running)
                await self.update_step(
                    step=step,
                    status=StepStatus.failed,
                    output=step.output if owns_output else None,
                )

            # This exit is reachable on v3 as well as v1 -- a run that dies by exception rather than
            # by a model verdict lands here -- and it persists failure_reason and then webhooks
            # itself, so redact once at the top and every consumer below sees the redacted string.
            run_secrets = (
                app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(task.workflow_run_id)
                if app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(task.workflow_run_id)
                else app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts()
            )
            if reason and run_secrets:
                reason = redact_secrets_from_text(reason, run_secrets)

            failure_category = app.AGENT_FUNCTION.classify_failure(
                reason, exception=exception, fallback_to_unknown=True, status=TaskStatus.failed
            )
            if any(category.get("category") == FailureCategory.BROWSER_ERROR for category in failure_category or []):
                unsolved_captcha_exception = await self._unsolved_captcha_exception(task)
                if unsolved_captcha_exception:
                    failure_category = app.AGENT_FUNCTION.classify_failure(
                        reason,
                        exception=exception,
                        fallback_to_unknown=True,
                        unsolved_captcha_exception=unsolved_captcha_exception,
                        status=TaskStatus.failed,
                    )
            LOG.info(
                "Task failure classified",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                organization_id=task.organization_id,
                task_status="failed",
                failure_category=failure_category,
                primary_failure_category=failure_category[0].get("category") if failure_category else None,
                failure_category_source="code_level",
                failure_category_path="exception",
            )
            updated_task = await self.update_task(
                task,
                status=TaskStatus.failed,
                failure_reason=reason,
                failure_category=failure_category,
            )

            if task.error_code_mapping and step is not None:
                await self._record_user_defined_errors(
                    task,
                    step,
                    browser_state,
                    updated_task.failure_reason if reason is not None else None,
                    run_secrets,
                )

            return True
        except TaskAlreadyCanceled:
            LOG.info(
                "Task is already canceled. Can't fail the task.",
            )
            return False
        except TaskAlreadyTimeout:
            LOG.info(
                "Task is already timed out. Can't fail the task.",
            )
            return False
        except InvalidTaskStatusTransition:
            LOG.warning(
                "Invalid task status transition while failing a task",
            )
            return False
        except Exception:
            LOG.exception(
                "Failed to update status and failure reason in database. Task might going to be time_out",
                failure_reason=reason,
            )
            return True

    # Span name intentionally differs from the method: this is the inner body
    # that actually runs a step (scrape, LLM call, action execution). It sits
    # under the "step_orchestration" span above. "step_body" vs the old
    # "skyvern.agent.step" makes the parent/child relationship obvious at a glance
    # on the dashboard. code.function still carries the qualname for grep.
    @traced(name="skyvern.agent.step_body", role="wrapper")
    async def agent_step(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine = RunEngine.skyvern_v1,
        organization: Organization | None = None,
        task_block: BaseTaskBlock | None = None,
        complete_verification: bool = True,
        cua_response: OpenAIResponse | None = None,
        llm_caller: LLMCaller | None = None,
        attempt_started_at: datetime | None = None,
        list_files_before: list[str] | None = None,
        start_url_site_error: StartUrlSiteError | None = None,
    ) -> tuple[Step, DetailedAgentStepOutput]:
        # task_id, step_id, workflow_run_id, organization_id overlap with auto-
        # attached context attrs from @traced. Kept because the Task/Step objects
        # are authoritative — context can lag if populated asynchronously.
        _step_span = otel_trace.get_current_span()
        _step_span.set_attribute("task_id", task.task_id)
        _step_span.set_attribute("step_id", step.step_id)
        _step_span.set_attribute("step_order", step.order)
        _step_span.set_attribute("step_retry", step.retry_index)
        _step_span.set_attribute("engine", str(engine))
        if task.workflow_run_id:
            _step_span.set_attribute("workflow_run_id", task.workflow_run_id)
        if task.organization_id:
            _step_span.set_attribute("organization_id", task.organization_id)
        detailed_agent_step_output = DetailedAgentStepOutput(
            scraped_page=None,
            extract_action_prompt=None,
            llm_response=None,
            actions=None,
            action_results=None,
            actions_and_results=None,
            cua_response=None,
            start_url_site_error=start_url_site_error,
            revoked_site_action=(lambda: browser_state.revoked_site_action(task.task_id, task.started_at))
            if isinstance(browser_state, RealBrowserState)
            else None,
        )
        step._inferring_action_instruction = False
        prefetched_summary_task: asyncio.Task[dict[str, Any]] | None = None
        artifact_tracker = _BackgroundArtifactTaskTracker()

        try:
            LOG.info(
                "Starting agent step",
                sampling=True,
                step_order=step.order,
                step_retry=step.retry_index,
            )

            # Update context with step_id for auto action/screenshot creation
            context = skyvern_context.current()
            if context:
                context.step_id = step.step_id
                context.step_retry_index = step.retry_index
                if not task.workflow_run_id and step.order == 0 and step.retry_index == 0:
                    await resolve_enrich_tree_for_context(
                        context,
                        task.task_id,
                        task.organization_id,
                        task_url=task.url,
                        log_context={"task_id": task.task_id},
                    )

            # execute_step still holds this pre-running reference and hands it to fail_task on a known
            # exception; update_step returns a fresh running row, so stamp download evidence onto this
            # object below to reach fail_task's single failed-step write.
            handoff_step = step
            step = await self.update_step(step=step, status=StepStatus.running)
            injected_actions = await app.AGENT_FUNCTION.prepare_step_execution(
                organization=organization, task=task, step=step, browser_state=browser_state
            )

            speculative_plan: SpeculativePlan | None = None
            reuse_speculative_llm_response = False
            speculative_llm_metadata: SpeculativeLLMMetadata | None = None
            without_page_information = False
            is_extraction_task = not task.navigation_goal and not isinstance(task_block, ValidationBlock)
            if context:
                speculative_plan = context.speculative_plans.pop(step.step_id, None)

            if speculative_plan:
                step.is_speculative = False
                scraped_page = speculative_plan.scraped_page
                extract_action_prompt = speculative_plan.extract_action_prompt
                use_caching = speculative_plan.use_caching
                json_response = speculative_plan.llm_json_response
                reuse_speculative_llm_response = json_response is not None
                speculative_llm_metadata = speculative_plan.llm_metadata
                prompt_name = speculative_plan.prompt_name
                # A consumed speculative plan is backed by a successful survivor scrape, so it counts
                # as a successful step-body scrape for the consecutive-attempt cap.
                if context is not None:
                    context.empty_page_recovery_attempts.pop(task.task_id, None)
                await self._persist_scrape_artifacts(
                    task=task,
                    step=step,
                    scraped_page=scraped_page,
                    context=context,
                )
            else:
                if is_extraction_task and engine not in CUA_ENGINES and injected_actions is None:
                    prefetched_summary_task = asyncio.create_task(
                        self._fetch_data_extraction_summary_response(task, step)
                    )
                    prefetched_summary_task.add_done_callback(_discard_background_task_result)

                try:
                    step_prompt = await self.build_and_record_step_prompt(
                        task,
                        step,
                        browser_state,
                        engine,
                        support_empty_page=bool(task_block and task_block._allow_blank_start),
                    )
                except ScrapingFailedBlankPage:
                    # The working page is a dead blank after the scrape ladder. If a survivor exists,
                    # recover by injecting a single ClosePageAction (no LLM); otherwise re-raise so
                    # the existing terminal handler fails the task exactly as on main.
                    recovery_actions = await self._empty_page_recovery_plan(
                        task,
                        step,
                        browser_state,
                        task_block=task_block,
                        attempt_started_at=attempt_started_at,
                        list_files_before=list_files_before,
                    )
                    if recovery_actions is None:
                        raise
                    if recovery_actions == []:
                        # A credited complete-on-download recovery: the download settled within its
                        # bounded grace. execute_step's single complete-on-download seam owns the one
                        # finalize + task completion, so return a completed (never failed) step here
                        # instead of tripping the zero-action failed-step path below.
                        detailed_agent_step_output.actions = []
                        step = await self.update_step(
                            step=step,
                            status=StepStatus.completed,
                            output=detailed_agent_step_output.to_agent_step_output(),
                        )
                        return step, detailed_agent_step_output
                    injected_actions = recovery_actions
                    scraped_page = ScrapedPage(
                        elements=[],
                        element_tree=[],
                        element_tree_trimmed=[],
                        _browser_state=browser_state,
                        _clean_up_func=None,
                        _scrape_exclude=None,
                    )
                    extract_action_prompt = ""
                    use_caching = False
                    prompt_name = ""
                    without_page_information = False
                    json_response = None
                else:
                    scraped_page = step_prompt.scraped_page
                    extract_action_prompt = step_prompt.extract_action_prompt
                    use_caching = step_prompt.use_caching
                    prompt_name = step_prompt.prompt_name
                    without_page_information = step_prompt.without_page_information
                    json_response = None
                    if context is not None:
                        context.empty_page_recovery_attempts.pop(task.task_id, None)

            detailed_agent_step_output.scraped_page = scraped_page
            detailed_agent_step_output.extract_action_prompt = extract_action_prompt
            (
                actions,
                pdf_auto_download_src,
                pdf_auto_download_used_bytes,
                allow_partial_multi_field_totp_plan,
            ) = await self._generate_step_actions(
                task=task,
                step=step,
                browser_state=browser_state,
                engine=engine,
                scraped_page=scraped_page,
                detailed_agent_step_output=detailed_agent_step_output,
                injected_actions=injected_actions,
                is_extraction_task=is_extraction_task,
                prefetched_summary_task=prefetched_summary_task,
                cua_response=cua_response,
                llm_caller=llm_caller,
                extract_action_prompt=extract_action_prompt,
                prompt_name=prompt_name,
                use_caching=use_caching,
                without_page_information=without_page_information,
                json_response=json_response,
                reuse_speculative_llm_response=reuse_speculative_llm_response,
                speculative_llm_metadata=speculative_llm_metadata,
                context=context,
                allowed_credential_parameter_keys=block_credential_parameter_keys(task_block, task.workflow_run_id),
            )

            detailed_agent_step_output.actions = actions
            record_validation_span_attrs(_step_span, task, actions)
            if len(actions) == 0:
                LOG.info(
                    "No actions to execute, marking step as failed",
                    step_order=step.order,
                    step_retry=step.retry_index,
                )
                step = await self.update_step(
                    step=step,
                    status=StepStatus.failed,
                    output=detailed_agent_step_output.to_agent_step_output(),
                )
                return step, detailed_agent_step_output

            actions, early_return = await self._execute_step_actions(
                task=task,
                step=step,
                browser_state=browser_state,
                engine=engine,
                scraped_page=scraped_page,
                complete_verification=complete_verification,
                actions=actions,
                detailed_agent_step_output=detailed_agent_step_output,
                pdf_auto_download_src=pdf_auto_download_src,
                pdf_auto_download_used_bytes=pdf_auto_download_used_bytes,
                file_download_false_click_eligible=isinstance(task_block, FileDownloadBlock),
                _step_span=_step_span,
                artifact_tracker=artifact_tracker,
                allow_partial_multi_field_totp_plan=allow_partial_multi_field_totp_plan,
            )
            if early_return is not None:
                return early_return
            return await self._finalize_step_execution(
                task=task,
                step=step,
                browser_state=browser_state,
                engine=engine,
                scraped_page=scraped_page,
                complete_verification=complete_verification,
                task_block=task_block,
                actions=actions,
                detailed_agent_step_output=detailed_agent_step_output,
            )
        except CancelledError:
            # A cancellation here is a deliberate stop (elapsed-time timeout / user cancel). Persist
            # the step as failed (shielded, so the write survives the cancel) for observability, then
            # re-raise so the cancellation actually halts the run. Returning instead would let the step
            # loop treat it as a retryable failure and keep executing past the timeout.
            current_context = skyvern_context.current()
            if current_context is not None:
                current_context.clear_multi_field_totp_state(task.task_id)
            LOG.info(
                "CancelledError in agent_step, marking step failed and re-raising",
                step_order=step.order,
                step_retry=step.retry_index,
            )
            detailed_agent_step_output.step_exception = "CancelledError"
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    self.update_step(
                        step=step,
                        status=StepStatus.failed,
                        output=detailed_agent_step_output.to_agent_step_output(),
                    )
                )
            raise
        except (
            UnsupportedActionType,
            UnsupportedTaskType,
            FailedToParseActionInstruction,
            ScrapingFailed,
            MissingBrowserStatePage,
            ScreenshotTargetClosed,
            BrowserSessionDegraded,
            USOnlyModelRequiredError,
        ) as e:
            # Stamp the accumulated step output (e.g. a download action's observed HTTP failure status)
            # onto the caller's step and re-raise unchanged. fail_task owns the single failed-step write
            # and persists this output, so the terminal update_task fold sees same-step evidence. No
            # await here: this branch adds no cancellation point and cannot double-write the step.
            detailed_agent_step_output.step_exception = e.__class__.__name__
            detailed_agent_step_output.instruction_failure = step._inferring_action_instruction
            handoff_step.output = detailed_agent_step_output.to_agent_step_output()
            handoff_step.last_llm_model = step.last_llm_model
            raise

        except Exception as e:
            if isinstance(e, _EXPECTED_STEP_FAILURES):
                LOG.warning(
                    "Expected exception in agent_step, marking step as failed",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    error_type=e.__class__.__name__,
                    exc_info=True,
                )
            else:
                LOG.exception(
                    "Unexpected exception in agent_step, marking step as failed",
                    step_order=step.order,
                    step_retry=step.retry_index,
                )
            detailed_agent_step_output.step_exception = e.__class__.__name__
            detailed_agent_step_output.instruction_failure = step._inferring_action_instruction
            failed_step = await self.update_step(
                step=step,
                status=StepStatus.failed,
                output=detailed_agent_step_output.to_agent_step_output(),
            )
            return failed_step, detailed_agent_step_output.get_clean_detailed_output()
        finally:
            try:
                await _cancel_pending_prefetch_task(prefetched_summary_task)
                await artifact_tracker.drain()
            except CancelledError:
                current_context = skyvern_context.current()
                if current_context is not None:
                    current_context.clear_multi_field_totp_state(task.task_id)
                raise

    @staticmethod
    def _download_identity_digest(path: str) -> str:
        return hashlib.sha256(normalize_download_identity(path).encode()).hexdigest()

    async def _execute_step_actions(
        self,
        *,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
        scraped_page: ScrapedPage,
        complete_verification: bool,
        actions: list[Action],
        detailed_agent_step_output: DetailedAgentStepOutput,
        pdf_auto_download_src: str | None,
        pdf_auto_download_used_bytes: bool,
        file_download_false_click_eligible: bool,
        _step_span: otel_trace.Span,
        artifact_tracker: _BackgroundArtifactTaskTracker,
        allow_partial_multi_field_totp_plan: bool = False,
    ) -> tuple[list[Action], tuple[Step, DetailedAgentStepOutput] | None]:
        # Execute the actions
        action_results: list[ActionResult] = []
        detailed_agent_step_output.action_results = action_results
        # filter out wait action if there are other actions in the list
        # we do this because WAIT action is considered as a failure
        # which will block following actions if we don't remove it from the list
        # if the list only contains WAIT action, we will execute WAIT action(s)
        if len(actions) > 1:
            wait_actions_to_skip = [action for action in actions if action.action_type == ActionType.WAIT]
            wait_actions_len = len(wait_actions_to_skip)
            # if there are wait actions and there are other actions in the list, skip wait actions
            # if we are using cached action plan, we don't skip wait actions
            if wait_actions_len > 0 and wait_actions_len < len(actions):
                actions = [action for action in actions if action.action_type != ActionType.WAIT]
                LOG.info(
                    "Skipping wait actions",
                    wait_actions_to_skip=wait_actions_to_skip,
                )

        # The complete batch is evaluated here — after WAIT filtering, and before any of it is
        # persisted, reported through a callback, slept on or executed.
        preflight_batch(actions, site="step_action_batch")

        # initialize list of tuples and set actions as the first element of each tuple so that in the case
        # of an exception, we can still see all the actions
        detailed_agent_step_output.actions_and_results = [(action, []) for action in actions]

        # build a linked action chain by the action_idx
        action_linked_list: list[ActionLinkedNode] = []
        element_id_to_action_index: dict[str, int] = dict()
        for action_idx, action in enumerate(actions):
            node = ActionLinkedNode(action=action)
            action_linked_list.append(node)

            if not isinstance(action, WebAction):
                continue

            previous_action_idx = element_id_to_action_index.get(action.element_id)
            if previous_action_idx is not None:
                previous_node = action_linked_list[previous_action_idx]
                previous_node.next = node

            element_id_to_action_index[action.element_id] = action_idx

        element_id_to_last_action: dict[str, int] = dict()
        totp_group_filled = False
        context = skyvern_context.ensure_context()
        attempt = context.multi_field_totp.get(task.task_id)
        totp_action_indices = (
            _multi_field_totp_action_indices(actions, attempt, allow_partial=allow_partial_multi_field_totp_plan)
            if attempt is not None
            else set()
        )
        first_totp_action_index = min(totp_action_indices, default=None)
        totp_dispatch_page = scraped_page
        for action_idx, action in enumerate(actions):
            _maybe_arm_multi_field_totp(action, task.task_id, carries_expected_value=action_idx in totp_action_indices)
        if (
            attempt
            and not totp_action_indices
            and any(
                isinstance(action, InputTextAction) and action.element_id in attempt.box_element_ids
                for action in actions
            )
        ):
            LOG.warning(
                "Multi-field TOTP plan rejected; executing ordinary inputs", task_id=task.task_id, step_order=step.order
            )
        LOG.info(
            "Executing actions",
            sampling=True,
            step_order=step.order,
            step_retry=step.retry_index,
            actions=actions,
        )
        try:
            wait_config = await get_or_create_wait_config(task.task_id, task.workflow_run_id, task.organization_id)
            base_delay = get_wait_time(wait_config, "inter_action_delay", default=0.5)
        except Exception:
            base_delay = 0.5
        for action_idx, action_node in enumerate(action_linked_list):
            await artifact_tracker.drain()

            # Polled per action, not once per step: the scrape and the LLM call that produced this
            # batch can take tens of seconds, so a cancel that lands after the step-start check would
            # otherwise let every action in the batch run anyway.
            canceled = await self._stop_step_if_run_canceled(
                task, step, detailed_agent_step_output, skipped_actions=len(action_linked_list) - action_idx
            )
            if canceled is not None:
                return actions, canceled
            if get_browser_connection_loss(browser_state) is not None:
                return actions, await self._fail_step_unless_run_canceled(task, step, detailed_agent_step_output)

            context = skyvern_context.ensure_context()
            if context.refresh_working_page:
                LOG.warning(
                    "Detected the signal to reload the page, going to reload and skip the rest of the actions",
                    step_order=step.order,
                )
                reload_started_at = naive_utc_now()
                await browser_state.reload_page()
                context.refresh_working_page = False
                action_result = ActionSuccess()
                action_result.step_order = step.order
                action_result.step_retry_number = step.retry_index
                action = ReloadPageAction(
                    reasoning="Something wrong with the current page, reload to continue",
                    status=ActionStatus.completed,
                    organization_id=task.organization_id,
                    workflow_run_id=task.workflow_run_id,
                    task_id=task.task_id,
                    step_id=step.step_id,
                    step_order=step.order,
                    action_order=action_idx,
                )
                # The reload it follows happened after the last scrape, so it carries no
                # observation of the page it is about to act on. Unstamped by construction: only
                # _generate_step_actions stamps, and this action never went through it.
                preflight_action(action, observed_page(), site="internal_refresh")
                detailed_agent_step_output.actions_and_results[action_idx] = (action, [action_result])
                action.started_at = reload_started_at
                action.finished_at = naive_utc_now()
                action.action_id = (await app.DATABASE.workflow_params.create_action(action=action)).action_id
                artifact_tracker.task = asyncio.create_task(
                    self.record_artifacts_after_action(task, step, browser_state, engine, action)
                )
                break

            action = action_node.action
            if attempt is not None and action_idx == first_totp_action_index and action_idx > 0:
                current_page = await browser_state.must_get_working_page()
                refreshed_binding = await _refresh_multi_field_totp_group_binding(
                    scraped_page,
                    current_page,
                    attempt,
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    step_id=step.step_id,
                )
                if isinstance(refreshed_binding, MultiFieldTotpBindingFailure):
                    context.clear_multi_field_totp_state(task.task_id)
                    for index in totp_action_indices:
                        _maybe_arm_multi_field_totp(actions[index], task.task_id, carries_expected_value=False)
                    LOG.warning(
                        "Multi-field TOTP plan rejected; stopping the batch to re-plan",
                        task_id=task.task_id,
                        step_order=step.order,
                    )
                    stop_result = ActionFailure(MultiFieldTotpGroupGone(), stop_execution_on_failure=True)
                    stop_result.skip_remaining_actions = True
                    stop_result.data = {"totp_group_gone": True, "replan": True}
                    stop_result.step_order = step.order
                    stop_result.step_retry_number = step.retry_index
                    action.status = ActionStatus.skipped
                    action.started_at = action.finished_at = naive_utc_now()
                    action.action_id = (
                        await app.DATABASE.workflow_params.create_action(
                            action=action_for_multi_field_totp_persistence(
                                action, app.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run(action.workflow_run_id)
                            )
                        )
                    ).action_id
                    detailed_agent_step_output.actions_and_results[action_idx] = (action, [stop_result])
                    action_results.append(stop_result)
                    step.output = detailed_agent_step_output.to_agent_step_output()
                    llm_caller = LLMCallerManager.get_llm_caller(task.task_id)
                    if llm_caller and action.tool_call_id:
                        llm_caller.add_tool_result(
                            {
                                "type": "tool_result",
                                "tool_use_id": action.tool_call_id,
                                "content": STALE_TARGET_TOOL_RESULT,
                            }
                        )
                    await app.AGENT_FUNCTION.post_action_execution(action)
                    return actions, await self._fail_step_unless_run_canceled(task, step, detailed_agent_step_output)
                previous_box_ids = list(attempt.box_element_ids)
                totp_dispatch_page, group = refreshed_binding
                attempt.box_element_ids = group
                for index in totp_action_indices:
                    group_action = actions[index]
                    assert isinstance(group_action, InputTextAction)
                    box_index = previous_box_ids.index(group_action.element_id)
                    group_action.element_id = group[box_index]
                    # Keep the planning cache identity; a fresh hash could expose autofilled digits.
                    group_action.skyvern_element_data = redact_multi_field_totp_element_data(
                        {**totp_dispatch_page.id_to_element_dict[group[box_index]], "page_url": totp_dispatch_page.url}
                    )
                    _maybe_arm_multi_field_totp(group_action, task.task_id, carries_expected_value=True)
            if isinstance(action, WebAction):
                previous_action_idx = element_id_to_last_action.get(action.element_id)
                if previous_action_idx is not None:
                    LOG.warning(
                        "Duplicate action element id.",
                        step_order=step.order,
                        action=action,
                    )

                    previous_action, previous_result = detailed_agent_step_output.actions_and_results[
                        previous_action_idx
                    ]
                    if len(previous_result) > 0 and previous_result[-1].success:
                        LOG.info(
                            "Previous action succeeded, but we'll still continue.",
                            step_order=step.order,
                            previous_action_id=previous_action.action_id,
                            previous_action_type=previous_action.action_type,
                            previous_result_success=True,
                        )
                    else:
                        LOG.warning(
                            "Previous action failed, so handle the next action.",
                            step_order=step.order,
                            previous_action_id=previous_action.action_id,
                            previous_action_type=previous_action.action_type,
                            previous_result_success=False if previous_result else None,
                        )

                element_id_to_last_action[action.element_id] = action_idx

            totp_armed = action_idx in totp_action_indices
            if totp_group_filled and totp_armed:
                results = [ActionSuccess(data={"totp_group_prefilled": True})]
                for result in results:
                    result.step_retry_number = step.retry_index
                    result.step_order = step.order
                action.status = ActionStatus.completed
                action.started_at = naive_utc_now()
                action.finished_at = naive_utc_now()
                persisted_action = await app.DATABASE.workflow_params.create_action(
                    action=action_for_multi_field_totp_persistence(
                        action, app.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run(action.workflow_run_id)
                    )
                )
                action.action_id = persisted_action.action_id
                detailed_agent_step_output.actions_and_results[action_idx] = (action, results)
                action_results.extend(results)
                step.output = detailed_agent_step_output.to_agent_step_output()
                await app.AGENT_FUNCTION.post_action_execution(action)
                _step_span.add_event(
                    "action.post_wait",
                    attributes={"wait_time_ms": 0, "action_idx": action_idx},
                )
                continue

            if engine != RunEngine.openai_cua:
                self.async_operation_pool.run_operation(task.task_id, AgentPhase.action)
            # A desktop surface has no page; its handlers act through the surface and refuse anything else.
            current_page = (
                None if isinstance(browser_state, SurfaceBrowserState) else await browser_state.must_get_working_page()
            )
            if isinstance(action, CompleteAction) and not complete_verification:
                # Do not verify the complete action when complete_verification is False
                # set verified to True will skip the completion verification
                action.verified = True

            # Tell the handler to skip the auto-completion Tab hack when the
            # next batched action would be broken by a focus change — e.g. a
            # KEYPRESS Enter or another action on the same element.
            if action.action_type == ActionType.INPUT_TEXT:
                next_action = (
                    action_linked_list[action_idx + 1].action if action_idx + 1 < len(action_linked_list) else None
                )
                if isinstance(next_action, KeypressAction) or (
                    isinstance(next_action, WebAction) and next_action.element_id == action.element_id
                ):
                    action.skip_auto_complete_tab = True
                action.stop_batch_after_dropdown_select = should_stop_batch_after_dropdown_select(next_action)

            dispatch_page = totp_dispatch_page if totp_armed else scraped_page
            if action_idx > 0 and not totp_armed and _external_otp_use(context, task.task_id) is not None:
                # The handler's own stale remap would run after the guard below and hand it a remounted Verify or
                # Resend it cannot classify; remap here so the guard and the click see the same control.
                refreshed = await _refresh_stale_web_action_before_dispatch(dispatch_page, current_page, action)
                if refreshed is not None:
                    dispatch_page, action = refreshed
            otp_dispatch, otp_refusal = await _guard_external_otp_dispatch(
                context, task.task_id, current_page, dispatch_page, action
            )
            dispatched_at = naive_utc_now()
            effect_token = otp_dispatch_effect.set(None)
            single_token = otp_single_dispatch.set(otp_dispatch is not None)
            otp_results: list[ActionResult] = []
            files_before_action: list[str] | None = None
            try:
                if otp_refusal is not None:
                    results = [otp_refusal]
                elif (
                    isinstance(action, ReloadPageAction)
                    and (recovered := await _recover_page_action(browser_state, task, current_page, action)) is not None
                ):
                    results = [
                        ActionSuccess()
                        if recovered
                        else ActionFailure(RuntimeError("page recovery withheld: submission or page identity changed"))
                    ]
                    results[0].skip_remaining_actions = True
                else:
                    if engine not in CUA_ENGINES and action.action_type in (ActionType.CLICK, ActionType.GOTO_URL):
                        with contained_effect("snapshot target action downloads", task_id=task.task_id):
                            run_id = resolve_run_download_id(
                                context, fallback_run_id=task.workflow_run_id or task.task_id
                            )
                            files_before_action = list_files_in_directory(
                                get_path_for_workflow_download_directory(run_id)
                            )
                            if task.browser_session_id:
                                async with asyncio.timeout(2):
                                    files, _ = await scope_session_downloads(
                                        organization_id=task.organization_id,
                                        browser_session_id=task.browser_session_id,
                                        run_id=run_id,
                                        attempt_started_at=None,
                                        include_partials=True,
                                        storage=app.STORAGE,
                                    )
                                files_before_action.extend(files)
                    results = await ActionHandler.handle_action(
                        scraped_page=dispatch_page,
                        task=task,
                        step=step,
                        page=current_page,
                        action=action,
                        file_download_false_click_eligible=file_download_false_click_eligible,
                        # Only actions after the first can be stale: an earlier action in this same batch
                        # may have remounted/reflowed this one's target away from the shared pre-batch scrape.
                        allow_stale_refresh=action_idx > 0,
                        computer_surface=(
                            await _computer_surface(task) or BrowserComputerSurface(current_page, dispatch_page)
                            if engine in CUA_ENGINES
                            else None
                        ),
                    )
                otp_results = results
            finally:
                # Before the context is restored, so a press that reached the page is kept even on cancellation.
                if otp_dispatch is not None and otp_refusal is None:
                    _note_external_otp_dispatch(context, task.task_id, otp_dispatch, otp_results, dispatched_at)
                otp_single_dispatch.reset(single_token)
                otp_dispatch_effect.reset(effect_token)
            await app.AGENT_FUNCTION.post_action_execution(action)
            detailed_agent_step_output.actions_and_results[action_idx] = (
                action,
                results,
            )
            if results and results[-1].target_site_failure_status is not None:
                detailed_agent_step_output.target_site_download_baseline = (
                    [self._download_identity_digest(path) for path in files_before_action]
                    if files_before_action is not None
                    else None
                )

            # Determine wait time between actions
            wait_time = random.uniform(base_delay, base_delay * 2) if base_delay > 0 else 0.0

            if totp_armed:
                wait_time = 0.0
                LOG.debug("TOTP: zero delay for armed group action", task_id=task.task_id, action_idx=action_idx)

            # Skip sleep and post-action artifacts for page-level SCROLL to preserve
            # scroll-driven JS state. Many pages enable buttons only while scrolled to
            # bottom (e.g. T&C "Agree" buttons) and re-disable them after any delay or
            # programmatic scroll. Sub-container scrolls don't affect page position, so they
            # keep normal sleep and artifact recording.
            is_page_level_scroll = action.action_type == ActionType.SCROLL and any(
                r.success and isinstance(r.data, dict) and r.data.get("page_level_scroll") for r in results
            )
            if is_page_level_scroll:
                wait_time = 0.0

            _step_span.add_event(
                "action.post_wait",
                attributes={"wait_time_ms": int(wait_time * 1000), "action_idx": action_idx},
            )
            await asyncio.sleep(wait_time)
            if not is_page_level_scroll:
                artifact_tracker.task = asyncio.create_task(
                    self.record_artifacts_after_action(task, step, browser_state, engine, action)
                )
            else:
                LOG.info(
                    "Skipping post-action artifacts for page-level scroll",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    action_idx=action_idx,
                )
            for result in results:
                result.step_retry_number = step.retry_index
                result.step_order = step.order
            step.output = detailed_agent_step_output.to_agent_step_output()
            action_results.extend(results)
            result_data = results[-1].data if results and isinstance(results[-1].data, dict) else None
            if (
                totp_armed
                and results
                and results[-1].success
                and result_data is not None
                and (result_data.get("totp_group_filled") is True or result_data.get("totp_group_prefilled") is True)
            ):
                totp_group_filled = True
            # Check the last result for this action. If that succeeded, assume the entire action is successful
            if results and results[-1].success:
                if pdf_auto_download_src and isinstance(action, DownloadFileAction):
                    actually_downloaded = pdf_auto_download_used_bytes or results[-1].download_triggered
                    if actually_downloaded:
                        mark_pdf_source_downloaded(pdf_auto_download_src)
                    pdf_auto_download_src = None
                LOG.info(
                    "Action succeeded",
                    sampling=True,
                    step_order=step.order,
                    step_retry=step.retry_index,
                    action_idx=action_idx,
                    action=action,
                    action_result=results,
                )
                if results[-1].skip_remaining_actions:
                    LOG.warning(
                        "Going to stop executing the remaining actions",
                        step_order=step.order,
                        step_retry=step.retry_index,
                        action_idx=action_idx,
                        action=action,
                        action_result=results,
                    )
                    break

            elif results and isinstance(action, DecisiveAction):
                LOG.warning(
                    "DecisiveAction failed, but not stopping execution and not retrying the step",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    action_idx=action_idx,
                    action=action,
                    action_result=results,
                )
                # A refused completion that asked to stop the batch must not let a later action in it run.
                if results[-1].skip_remaining_actions:
                    break
            elif results and not results[-1].success and not results[-1].stop_execution_on_failure:
                LOG.warning(
                    "Action failed, but not stopping execution",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    action_idx=action_idx,
                    action=action,
                    action_result=results,
                )
            else:
                # A failure that set skip_remaining_actions must not fall through to the duplicate
                # element id, or the action it was protecting against gets replayed anyway.
                if action_node.next is not None and (not results or not results[-1].skip_remaining_actions):
                    LOG.warning(
                        "Action failed, but have duplicated element id in the action list. Continue excuting.",
                        step_order=step.order,
                        step_retry=step.retry_index,
                        action_idx=action_idx,
                        action=action,
                        next_action_id=action_node.next.action.action_id,
                        next_action_type=action_node.next.action.action_type,
                        action_result=results,
                    )
                    continue

                LOG.warning(
                    "Action failed, marking step as failed",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    action_idx=action_idx,
                    action=action,
                    action_result=results,
                    actions_and_results=detailed_agent_step_output.actions_and_results,
                )
                # if the action failed, don't execute the rest of the actions, mark the step as failed, and retry
                return actions, await self._fail_step_unless_run_canceled(task, step, detailed_agent_step_output)

        await artifact_tracker.drain()
        if get_browser_connection_loss(browser_state) is not None:
            return actions, await self._fail_step_unless_run_canceled(task, step, detailed_agent_step_output)
        # A cancel landing during the last action would otherwise reach extraction and completion.
        return actions, await self._stop_step_if_run_canceled(task, step, detailed_agent_step_output, skipped_actions=0)

    async def _fail_step_unless_run_canceled(
        self, task: Task, step: Step, detailed_agent_step_output: DetailedAgentStepOutput
    ) -> tuple[Step, DetailedAgentStepOutput]:
        # A cancel that landed during the failing action decides how the step ends, not the failure.
        canceled = await self._stop_step_if_run_canceled(task, step, detailed_agent_step_output, skipped_actions=0)
        if canceled is not None:
            return canceled
        failed_step = await self.update_step(
            step=step,
            status=StepStatus.failed,
            output=detailed_agent_step_output.to_agent_step_output(),
        )
        return failed_step, detailed_agent_step_output.get_clean_detailed_output()

    async def _stop_step_if_run_canceled(
        self,
        task: Task,
        step: Step,
        detailed_agent_step_output: DetailedAgentStepOutput,
        skipped_actions: int,
    ) -> tuple[Step, DetailedAgentStepOutput] | None:
        cancellation = await read_run_cancellation(task)
        if cancellation is None:
            return None
        LOG.info(
            "Run is no longer active, stopping the step",
            step_order=step.order,
            step_retry=step.retry_index,
            skipped_actions=skipped_actions,
        )
        detailed_agent_step_output.run_cancellation = cancellation
        canceled_step = await self.update_step(
            step=step,
            status=StepStatus.canceled,
            output=detailed_agent_step_output.to_agent_step_output(),
            is_last=True,
        )
        return canceled_step, detailed_agent_step_output.get_clean_detailed_output()

    async def _finalize_step_execution(
        self,
        *,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
        scraped_page: ScrapedPage,
        complete_verification: bool,
        task_block: BaseTaskBlock | None,
        actions: list[Action],
        detailed_agent_step_output: DetailedAgentStepOutput,
    ) -> tuple[Step, DetailedAgentStepOutput]:
        assert detailed_agent_step_output.actions_and_results is not None

        LOG.info(
            "Actions executed successfully, marking step as completed",
            sampling=True,
            step_order=step.order,
            step_retry=step.retry_index,
            action_results=detailed_agent_step_output.action_results,
        )

        # Check if Skyvern already returned a complete action, if so, don't run user goal check
        has_decisive_action = False
        if detailed_agent_step_output and detailed_agent_step_output.actions_and_results:
            for action, results in detailed_agent_step_output.actions_and_results:
                if isinstance(action, DecisiveAction):
                    has_decisive_action = True
                    break

        task_completes_on_download = task_block and task_block.complete_on_download and task.workflow_run_id
        enable_parallel_verification = False
        if (
            not has_decisive_action
            and not task_completes_on_download
            and not isinstance(task_block, ActionBlock)
            and complete_verification
            and (task.navigation_goal or task.complete_criterion)
        ):
            disable_user_goal_check = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "DISABLE_USER_GOAL_CHECK",
                task.task_id,
                properties={"task_url": task.url, "organization_id": task.organization_id},
            )

            # Parallel verification is always enabled (user goal check deferred to handle_completed_step)
            enable_parallel_verification = not disable_user_goal_check

        # if the last action is complete and is successful, check if there's a data extraction goal
        # if task has navigation goal and extraction goal at the same time, handle ExtractAction before marking step as completed
        # skip when the step already ran a successful planner-emitted EXTRACT action — re-extracting would be a duplicate
        step_has_successful_extract = any(
            executed_action.action_type == ActionType.EXTRACT and any(result.success for result in results)
            for executed_action, results in detailed_agent_step_output.actions_and_results
        )
        if (
            task.navigation_goal
            and task.data_extraction_goal
            and not step_has_successful_extract
            and self.step_has_completed_goal(detailed_agent_step_output)
        ):
            working_page = await browser_state.must_get_working_page()
            # refresh task in case the extracted information is updated previously
            refreshed_task = await app.DATABASE.tasks.get_task(task.task_id, task.organization_id)
            assert refreshed_task is not None
            task = refreshed_task
            extract_action = await self.create_extract_action(task, step, scraped_page)
            extract_results = await ActionHandler.handle_action(scraped_page, task, step, working_page, extract_action)
            await app.AGENT_FUNCTION.post_action_execution(extract_action)
            detailed_agent_step_output.actions_and_results.append((extract_action, extract_results))
            canceled = await self._stop_step_if_run_canceled(task, step, detailed_agent_step_output, skipped_actions=0)
            if canceled is not None:
                return canceled

        # If no action errors return the agent state and output
        completed_step = await self.update_step(
            step=step,
            status=StepStatus.completed,
            output=detailed_agent_step_output.to_agent_step_output(),
        )
        if enable_parallel_verification:
            completed_step.speculative_original_status = StepStatus.completed
        return completed_step, detailed_agent_step_output.get_clean_detailed_output()

    async def _generate_step_actions(
        self,
        *,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
        scraped_page: ScrapedPage,
        detailed_agent_step_output: DetailedAgentStepOutput,
        injected_actions: list[Action] | None,
        is_extraction_task: bool,
        prefetched_summary_task: asyncio.Task[dict[str, Any]] | None,
        cua_response: OpenAIResponse | None,
        llm_caller: LLMCaller | None,
        extract_action_prompt: str,
        prompt_name: str,
        use_caching: bool,
        without_page_information: bool,
        json_response: dict[str, Any] | None,
        reuse_speculative_llm_response: bool,
        speculative_llm_metadata: SpeculativeLLMMetadata | None,
        context: SkyvernContext | None,
        allowed_credential_parameter_keys: Sequence[str] | None = None,
    ) -> tuple[list[Action], str | None, bool, bool]:
        pdf_auto_download_src: str | None = None
        pdf_auto_download_used_bytes = False
        allow_partial_multi_field_totp_plan = False
        actions: list[Action]
        # Provenance is opt-in per branch, so a branch added later is unstamped until someone
        # decides it was derived from the scrape. A blanket stamp at the end of this method had the
        # opposite default and silently gave runtime-synthesized actions provenance they never had.
        derived_from_scrape = False
        # If prepare_step_execution injected actions (e.g. proactive captcha solving),
        # skip LLM entirely and use the injected actions directly.
        if injected_actions is not None:
            LOG.info(
                "Using injected actions from prepare_step_execution, skipping LLM",
                step_id=step.step_id,
                num_actions=len(injected_actions),
                action_types=[a.action_type for a in injected_actions],
            )
            actions = injected_actions
        elif engine == RunEngine.openai_cua:
            derived_from_scrape = True
            actions, new_cua_response = await self._generate_cua_actions(
                task=task,
                step=step,
                scraped_page=scraped_page,
                previous_response=cua_response,
                engine=engine,
                allowed_credential_parameter_keys=allowed_credential_parameter_keys,
            )
            detailed_agent_step_output.cua_response = new_cua_response
        elif engine == RunEngine.anthropic_cua:
            assert llm_caller is not None
            derived_from_scrape = True
            actions = await self._generate_anthropic_actions(
                task=task,
                step=step,
                scraped_page=scraped_page,
                llm_caller=llm_caller,
                allowed_credential_parameter_keys=allowed_credential_parameter_keys,
            )
        elif engine == RunEngine.ui_tars and not await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
            "DISABLE_UI_TARS_CUA",
            task.workflow_run_id or task.task_id,
            properties={"organization_id": task.organization_id},
        ):
            assert llm_caller is not None
            derived_from_scrape = True
            actions = await self._generate_ui_tars_actions(
                task=task,
                step=step,
                scraped_page=scraped_page,
                llm_caller=llm_caller,
            )
        else:
            if is_extraction_task:
                derived_from_scrape = True
                actions = [
                    await self.create_extract_action(
                        task,
                        step,
                        scraped_page,
                        prefetched_summary_task=prefetched_summary_task,
                    )
                ]
            else:
                llm_key_override = task.llm_key
                # FIXME: Redundant engine check?
                if engine in CUA_ENGINES:
                    self.async_operation_pool.run_operation(task.task_id, AgentPhase.llm)
                    llm_key_override = None

                llm_api_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(
                    llm_key_override, default=get_org_aware_primary_llm_api_handler()
                )
                # Add caching flag to context for monitoring
                if use_caching:
                    context = skyvern_context.current()
                    if context:
                        context.use_prompt_caching = True

                if not reuse_speculative_llm_response:
                    json_response = await llm_api_handler(
                        prompt=extract_action_prompt,
                        prompt_name=prompt_name,
                        step=step,
                        screenshots=[] if without_page_information else scraped_page.screenshots,
                        system_prompt=task.workflow_system_prompt,
                    )
                else:
                    LOG.debug(
                        "Using speculative extract-actions response",
                        step_id=step.step_id,
                    )
                if json_response is None:
                    raise MissingExtractActionsResponse()
                try:
                    # Check for PDF viewer: either <embed type="application/pdf"> or
                    # Edge's PDF interstitial <iframe src="data:application/pdf;base64,...">
                    pdf_src = scraped_page.check_pdf_viewer_embed()
                    if not pdf_src:
                        pdf_src = await scraped_page.check_pdf_iframe()
                    if pdf_src and not should_auto_download_pdf(pdf_src):
                        LOG.info(
                            "PDF source already downloaded, skipping auto-download",
                            step_id=step.step_id,
                        )
                        pdf_src = None
                    if pdf_src:
                        LOG.info("Generate DownloadFileAction for PDF viewer page", step_id=step.step_id)
                        pdf_bytes: bytes | None = None
                        download_url: str | None = None

                        # Check if the src is a data URI with base64 encoded PDF
                        # Format: data:application/pdf[;charset=...];base64,<base64_data>
                        if pdf_src.startswith("data:application/pdf"):
                            # Use more precise regex to extract base64 data after the base64, prefix
                            # This pattern matches: data:application/pdf[;optional_params];base64,<data>
                            m = re.search(r"data:application/pdf[^;]*;base64,(.+)", pdf_src, re.S)
                            if not m:
                                raise PDFEmbedBase64DecodeError(
                                    pdf_embed_src=pdf_src,
                                    reason="Failed to extract base64 data from PDF embed src. Expected format: data:application/pdf[;charset=...];base64,<data>",
                                )

                            base64_data = m.group(1)
                            LOG.info(
                                "Found base64 data in PDF src",
                                step_id=step.step_id,
                                base64_data_length=len(base64_data),
                            )

                            # Decode base64 data with error handling
                            try:
                                pdf_bytes = base64.b64decode(base64_data, validate=True)
                            except Exception as e:
                                raise PDFEmbedBase64DecodeError(
                                    pdf_embed_src=pdf_src,
                                    reason=f"Failed to decode base64 data: {str(e)}",
                                ) from e
                        else:
                            # If not a data URI, treat it as a URL
                            LOG.info(
                                "Found PDF src as URL (not base64 data)",
                                step_id=step.step_id,
                                download_url=pdf_src,
                            )
                            download_url = pdf_src

                        # The PDF src came out of the scraped element tree.
                        derived_from_scrape = True
                        actions = [
                            DownloadFileAction(
                                reasoning="Downloading the file from the PDF viewer.",
                                organization_id=task.organization_id,
                                workflow_run_id=task.workflow_run_id,
                                task_id=task.task_id,
                                step_id=step.step_id,
                                step_order=step.order,
                                action_order=0,
                                file_name=f"{uuid.uuid4()}.pdf",
                                byte=pdf_bytes,
                                download_url=download_url,
                                download=True,
                            )
                        ]
                        pdf_auto_download_src = pdf_src
                        pdf_auto_download_used_bytes = pdf_bytes is not None
                    else:
                        otp_result = await self.handle_potential_OTP_actions(
                            task,
                            step,
                            scraped_page,
                            browser_state,
                            json_response,
                            allowed_credential_parameter_keys=allowed_credential_parameter_keys,
                        )
                        otp_json_response, otp_actions = otp_result
                        allow_partial_multi_field_totp_plan = _planner_confirmed_verification_code_intent(
                            otp_json_response
                        )
                        if isinstance(otp_result, ReplacedOTPPlan) or otp_actions:
                            detailed_agent_step_output.llm_response = otp_json_response
                            actions = otp_actions
                        else:
                            derived_from_scrape = True
                            actions = parse_actions(
                                task,
                                step.step_id,
                                step.order,
                                scraped_page,
                                _require_actions_payload(json_response),
                            )
                            if not actions and (
                                terminate_action := _terminate_action_from_llm_error_code(task, step, json_response)
                            ):
                                LOG.warning(
                                    "No actions planned but the model named a mapped error code, terminating",
                                    task_id=task.task_id,
                                    step_id=step.step_id,
                                    error_codes=[error.error_code for error in terminate_action.errors],
                                )
                                derived_from_scrape = False
                                actions = [terminate_action]

                    if context:
                        _release_planned_otp_code(context, task.task_id, actions)
                except MailboxNeedsReconnect as exc:
                    actions = [mailbox_reconnect_action(task, step, exc.provider)]
                except NoTOTPVerificationCodeFound as e:
                    # Surface only the source poll_otp_value actually queried so
                    # the failure_reason tells the customer which delivery endpoint
                    # went silent.
                    timeout_reasoning = _build_totp_timeout_reasoning(task, e.webhook_diagnostics, e.sources_checked)
                    LOG.warning(
                        "TOTP polling timed out — terminating task",
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                        totp_verification_url=strip_query_params(task.totp_verification_url)
                        if task.totp_verification_url
                        else None,
                        totp_identifier=task.totp_identifier,
                        organization_id=task.organization_id,
                    )
                    actions = [
                        TerminateAction(
                            organization_id=task.organization_id,
                            workflow_run_id=task.workflow_run_id,
                            task_id=task.task_id,
                            step_id=step.step_id,
                            step_order=step.order,
                            action_order=0,
                            reasoning=timeout_reasoning,
                            intention=timeout_reasoning,
                            errors=[TimeoutGetTOTPVerificationCodeError().to_user_defined_error()],
                        )
                    ]
                except FailedToGetTOTPVerificationCode as e:
                    actions = [
                        TerminateAction(
                            reasoning=f"Failed to get TOTP verification code. Going to terminate. Reason: {e.reason}",
                            intention=f"Failed to get TOTP verification code. Going to terminate. Reason: {e.reason}",
                            organization_id=task.organization_id,
                            workflow_run_id=task.workflow_run_id,
                            task_id=task.task_id,
                            step_id=step.step_id,
                            step_order=step.order,
                            action_order=0,
                            errors=[GetTOTPVerificationCodeError(reason=e.reason).to_user_defined_error()],
                        )
                    ]

                if reuse_speculative_llm_response and speculative_llm_metadata:
                    await self._persist_speculative_llm_metadata(
                        step,
                        speculative_llm_metadata,
                        screenshots=scraped_page.screenshots,
                    )
                    speculative_llm_metadata = None
        if derived_from_scrape:
            # Only actions the scrape produced may carry its provenance. Everything else here —
            # actions injected before the scrape ran, a magic-link navigation aimed at a page nobody
            # scraped, a TOTP timeout terminate — stays unstamped and is judged on that.
            stamp_parsed_actions(actions)
        return actions, pdf_auto_download_src, pdf_auto_download_used_bytes, allow_partial_multi_field_totp_plan

    async def _generate_cua_actions(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        previous_response: OpenAIResponse | None = None,
        engine: RunEngine = RunEngine.openai_cua,
        allowed_credential_parameter_keys: Sequence[str] | None = None,
    ) -> tuple[list[Action], OpenAIResponse | None]:
        cua_model = app.OPENAI_CUA_MODEL
        if run_us_only_llm_key():
            raise USOnlyModelRequiredError(cua_model)
        # The CUA tool must declare the browser's real viewport so returned coordinates land in the
        # page's own space. The live viewport can be smaller than the settings default, so read it
        # from the scraped page rather than assuming BROWSER_WIDTH/HEIGHT.
        cua_window_dimension = (
            cast(Resolution, scraped_page.window_dimension)
            if scraped_page.window_dimension
            else Resolution(width=settings.BROWSER_WIDTH, height=settings.BROWSER_HEIGHT)
        )
        if not previous_response:
            # this is the first step
            first_response: OpenAIResponse = await app.OPENAI_CLIENT.responses.create(
                model=cua_model,
                tools=[
                    {
                        "type": "computer_use_preview",
                        "display_width": cua_window_dimension["width"],
                        "display_height": cua_window_dimension["height"],
                        "environment": "browser",
                    }
                ],
                input=[
                    {
                        "role": "user",
                        "content": task.navigation_goal,
                    }
                ],
                reasoning={
                    "generate_summary": "concise",
                },
                truncation="auto",
                temperature=0,
            )
            previous_response = first_response
            input_tokens = first_response.usage.input_tokens or 0
            output_tokens = first_response.usage.output_tokens or 0
            first_response.usage.total_tokens or 0
            cached_tokens = first_response.usage.input_tokens_details.cached_tokens or 0
            reasoning_tokens = first_response.usage.output_tokens_details.reasoning_tokens or 0
            llm_cost = (3.0 / 1000000) * input_tokens + (12.0 / 1000000) * output_tokens
            await app.DATABASE.tasks.update_step(
                task_id=task.task_id,
                step_id=step.step_id,
                organization_id=task.organization_id,
                incremental_cost=llm_cost,
                incremental_input_tokens=input_tokens if input_tokens > 0 else None,
                incremental_output_tokens=output_tokens if output_tokens > 0 else None,
                incremental_reasoning_tokens=reasoning_tokens if reasoning_tokens > 0 else None,
                incremental_cached_tokens=cached_tokens if cached_tokens > 0 else None,
            )
        if not scraped_page.screenshots:
            return [], previous_response

        computer_calls = [item for item in previous_response.output if item.type == "computer_call"]
        reasonings = [item for item in previous_response.output if item.type == "reasoning"]
        assistant_messages = [
            item for item in previous_response.output if item.type == "message" and item.role == "assistant"
        ]
        last_call_id = None
        if computer_calls:
            last_call_id = computer_calls[-1].call_id

        screenshot_base64 = base64.b64encode(scraped_page.screenshots[0]).decode("utf-8")
        if last_call_id is None:
            current_context = skyvern_context.ensure_context()
            reasoning = reasonings[0].summary[0].text if reasonings and reasonings[0].summary else None
            assistant_message: str | None = None
            if assistant_messages:
                assistant_message = "\n".join(
                    part.text for part in assistant_messages[-1].content if getattr(part, "text", None)
                )
            cua_question = assistant_message
            resp_content = None
            if task.task_id in current_context.totp_codes:
                verification_code = current_context.totp_codes[task.task_id]
                current_context.totp_codes.pop(task.task_id)
                current_context.register_secret_value(verification_code)
                _register_runtime_otp_value_best_effort(task.workflow_run_id, verification_code)
                LOG.info(
                    "Using verification code from context",
                    task_id=task.task_id,
                    verification_code=verification_code,
                )
                resp_content = f"Here is the verification code: {verification_code}"
            else:
                # try address the conversation with the context we have
                skyvern_repsonse_prompt = load_prompt_with_elements(
                    element_tree_builder=scraped_page,
                    prompt_engine=prompt_engine,
                    template_name="cua-answer-question",
                    navigation_goal=task.navigation_goal,
                    assistant_reasoning=reasoning,
                    assistant_message=assistant_message,
                )
                skyvern_response = await get_org_aware_primary_llm_api_handler(default=app.LLM_API_HANDLER)(
                    prompt=skyvern_repsonse_prompt,
                    prompt_name="cua-answer-question",
                    step=step,
                    screenshots=scraped_page.screenshots,
                    system_prompt=task.workflow_system_prompt,
                )
                LOG.info("Skyvern response to CUA question", **llm_response_log_metadata(skyvern_response))
                cua_question = cua_question or skyvern_response.get("question_or_decision")
                resp_content = skyvern_response.get("answer")
                if not resp_content:
                    resp_content = "I don't know. Can you help me make the best decision to achieve the goal?"
                else:
                    resp_content = f"{resp_content}\n\n{CUA_EXECUTE_ACTIONS_DIRECTIVE}"
            # The Computer tool rejects a user-supplied input_image when the request also threads a
            # previous response, so this visual turn must be a fresh, self-contained request. Restate
            # the navigation goal and the question being answered so a context-dependent answer (e.g.
            # "yes", "the second option") is not detached from what it responds to.
            continuation_sections = [f"Task: {task.navigation_goal}"]
            if cua_question:
                continuation_sections.append(f"Question or decision to address: {cua_question}")
            continuation_sections.append(resp_content)
            continuation_content = "\n\n".join(continuation_sections)
            current_response = await app.OPENAI_CLIENT.responses.create(
                model=cua_model,
                tools=[
                    {
                        "type": "computer_use_preview",
                        "display_width": cua_window_dimension["width"],
                        "display_height": cua_window_dimension["height"],
                        "environment": "browser",
                    }
                ],
                input=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": continuation_content},
                            {
                                "type": "input_image",
                                "image_url": f"data:image/png;base64,{screenshot_base64}",
                            },
                        ],
                    },
                ],
                reasoning={"generate_summary": "concise"},
                truncation="auto",
                temperature=0,
            )
        else:
            last_computer_call = computer_calls[-1]
            computer_call_input = {
                "call_id": last_call_id,
                "type": "computer_call_output",
                "output": {
                    "type": "input_image",
                    "image_url": f"data:image/png;base64,{screenshot_base64}",
                },
            }
            if last_computer_call.pending_safety_checks:
                pending_checks = [check.model_dump() for check in last_computer_call.pending_safety_checks]
                computer_call_input["acknowledged_safety_checks"] = pending_checks

            current_response = await app.OPENAI_CLIENT.responses.create(
                model=cua_model,
                previous_response_id=previous_response.id,
                tools=[
                    {
                        "type": "computer_use_preview",
                        "display_width": cua_window_dimension["width"],
                        "display_height": cua_window_dimension["height"],
                        "environment": "browser",
                    }
                ],
                input=[computer_call_input],
                reasoning={
                    "generate_summary": "concise",
                },
                truncation="auto",
                temperature=0,
            )
        input_tokens = current_response.usage.input_tokens or 0
        output_tokens = current_response.usage.output_tokens or 0
        current_response.usage.total_tokens or 0
        cached_tokens = current_response.usage.input_tokens_details.cached_tokens or 0
        reasoning_tokens = current_response.usage.output_tokens_details.reasoning_tokens or 0
        llm_cost = (3.0 / 1000000) * input_tokens + (12.0 / 1000000) * output_tokens
        await app.DATABASE.tasks.update_step(
            task_id=task.task_id,
            step_id=step.step_id,
            organization_id=task.organization_id,
            incremental_cost=llm_cost,
            incremental_input_tokens=input_tokens if input_tokens > 0 else None,
            incremental_output_tokens=output_tokens if output_tokens > 0 else None,
            incremental_reasoning_tokens=reasoning_tokens if reasoning_tokens > 0 else None,
            incremental_cached_tokens=cached_tokens if cached_tokens > 0 else None,
        )

        return await parse_cua_actions(
            task, step, current_response, allowed_credential_parameter_keys, page_url=scraped_page.url
        ), current_response

    async def _generate_anthropic_actions(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        llm_caller: LLMCaller,
        allowed_credential_parameter_keys: Sequence[str] | None = None,
    ) -> list[Action]:
        LOG.info(
            "Anthropic CU call starts",
            tool_results_count=len(llm_caller.current_tool_results),
            message_length=len(llm_caller.message_history),
        )
        if llm_caller.current_tool_results:
            llm_caller.message_history.append({"role": "user", "content": llm_caller.current_tool_results})
            llm_caller.clear_tool_results()
            LOG.info(
                "Anthropic CU call - appended tool result message to message history and cleared cached tool results",
                message=llm_caller.current_tool_results,
                message_length=len(llm_caller.message_history),
            )
        type = "computer_20250124"
        betas = ["computer-use-2025-01-24"]
        # according to https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool
        # "computer-use-2025-11-24" for Opus 4.5 to 4.7, Sonnet 4.6 and Bedrock Sonnet 5.5
        # "computer-use-2025-01-24" for Sonnet 4.5, Haiku 4.5, Opus 4.1, Sonnet 4, Opus 4, and Sonnet 3.7 (deprecated)

        key = llm_caller.llm_key
        uses_new_computer_tool = ("OPUS" in key and any(v in key for v in ("4.5", "4.6", "4.7"))) or (
            "SONNET" in key and any(v in key for v in ("4.6", "5.5"))
        )
        if uses_new_computer_tool:
            type = "computer_20251124"
            betas = ["computer-use-2025-11-24"]
        # These are placeholder dimensions: LLMCaller.call rewrites display_*_px to the screenshot
        # resize target derived from the live window_dimension (passed below) before the request, so
        # a dynamic viewport is already reflected there. Do not special-case it here.
        tools = [
            {
                "type": type,
                "name": "computer",
                "display_height_px": settings.BROWSER_HEIGHT,
                "display_width_px": settings.BROWSER_WIDTH,
            }
        ]
        thinking: dict[str, Any]
        output_config: dict[str, Any] | None
        if LLMAPIHandlerFactory.requires_adaptive_thinking(llm_caller.llm_config.model_name):
            thinking = {"type": "adaptive"}
            output_config = {"effort": LLMAPIHandlerFactory.ADAPTIVE_THINKING_EFFORT}
        else:
            thinking = {"type": "enabled", "budget_tokens": 1024}
            output_config = None
        window_dimension = cast(Resolution, scraped_page.window_dimension) if scraped_page.window_dimension else None
        call_kwargs: dict[str, Any] = {
            "step": step,
            "screenshots": scraped_page.screenshots,
            "prompt_name": "anthropic-cua",
            "use_message_history": True,
            "tools": tools,
            "raw_response": True,
            "betas": betas,
            "thinking": thinking,
            "window_dimension": window_dimension,
        }
        if output_config is not None:
            call_kwargs["output_config"] = output_config
        if not llm_caller.message_history:
            # ExtractionBlock stores its prompt in data_extraction_goal rather than navigation_goal.
            # Fall back so the first CUA turn still carries an instruction.
            first_turn_prompt = task.navigation_goal or task.data_extraction_goal
            llm_response = await llm_caller.call(
                prompt=first_turn_prompt,
                **call_kwargs,
            )
        else:
            current_context = skyvern_context.ensure_context()
            resp_content = None
            if task.task_id in current_context.totp_codes:
                verification_code = current_context.totp_codes[task.task_id]
                current_context.totp_codes.pop(task.task_id)
                current_context.register_secret_value(verification_code)
                _register_runtime_otp_value_best_effort(task.workflow_run_id, verification_code)
                LOG.info(
                    "Using verification code from context for anthropic CU call",
                    task_id=task.task_id,
                    verification_code=verification_code,
                )
                resp_content = f"Here is the verification code: {verification_code}"

            llm_response = await llm_caller.call(
                prompt=resp_content,
                **call_kwargs,
            )
        assistant_content = llm_response["content"]
        llm_caller.message_history.append({"role": "assistant", "content": assistant_content})

        actions = await parse_anthropic_actions(
            task,
            step,
            assistant_content,
            window_dimension or llm_caller.browser_window_dimension,
            llm_caller.get_screenshot_resize_target_dimension(window_dimension),
            allowed_credential_parameter_keys,
            page_url=scraped_page.url,
        )
        return actions

    async def _generate_ui_tars_actions(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        llm_caller: LLMCaller,
    ) -> list[Action]:
        """Generate actions using UI-TARS (Seed1.5-VL) model through the LLMCaller pattern."""

        LOG.info(
            "UI-TARS action generation starts",
            step_order=step.order,
        )

        # Ensure we have a UITarsLLMCaller instance
        if not isinstance(llm_caller, UITarsLLMCaller):
            raise ValueError(f"Expected UITarsLLMCaller, got {type(llm_caller)}")

        # Add the current screenshot to conversation
        if scraped_page.screenshots:
            llm_caller.add_screenshot(scraped_page.screenshots[0])
        else:
            LOG.error("No screenshots found, skipping UI-TARS action generation")
            raise ValueError("No screenshots found, skipping UI-TARS action generation")

        # Generate response using the LLMCaller
        response_content = await llm_caller.generate_ui_tars_response(step)

        LOG.info("UI-TARS raw response", **llm_response_log_metadata(response_content))

        window_dimension = (
            cast(Resolution, scraped_page.window_dimension)
            if scraped_page.window_dimension
            else Resolution(width=1920, height=1080)
        )
        LOG.info(f"UI-TARS browser window dimension: {window_dimension}")

        actions = await parse_ui_tars_actions(task, step, response_content, window_dimension)

        LOG.info(
            "UI-TARS action generation completed",
            actions_count=len(actions),
        )

        return actions

    async def _speculate_next_step_plan(
        self,
        organization: Organization,
        task: Task,
        current_step: Step,
        next_step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
    ) -> SpeculativePlan | None:
        if engine in CUA_ENGINES:
            LOG.info(
                "Skipping speculative extract-actions for CUA engine",
                step_id=current_step.step_id,
                task_id=task.task_id,
            )
            return None

        ctx = skyvern_context.current()
        if ctx and ctx.script_mode:
            LOG.debug(
                "Skipping speculative extract-actions in script_mode workflow",
                step_id=current_step.step_id,
                task_id=task.task_id,
            )
            return None

        # Brief back-off so verification can short-circuit cheap CompleteAction cases
        # before we start the speculative scrape.
        await asyncio.sleep(0.3)

        try:
            next_step.is_speculative = True

            if page := await browser_state.get_working_page():
                await self.register_async_operations(organization, task, page)

            step_prompt = await self.build_and_record_step_prompt(
                task,
                next_step,
                browser_state,
                engine,
                persist_artifacts=False,
            )
            scraped_page = step_prompt.scraped_page
            extract_action_prompt = step_prompt.extract_action_prompt
            use_caching = step_prompt.use_caching
            prompt_name = step_prompt.prompt_name
            without_page_information = step_prompt.without_page_information

            if scraped_page.check_pdf_viewer_embed():
                next_step.is_speculative = False
                LOG.info("Skipping speculative extract-actions for PDF viewer page", step_id=current_step.step_id)
                return None

            llm_api_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(
                task.llm_key,
                default=get_org_aware_primary_llm_api_handler(),
            )

            self.async_operation_pool.run_operation(task.task_id, AgentPhase.llm)

            llm_json_response = await llm_api_handler(
                prompt=extract_action_prompt,
                prompt_name=prompt_name,
                step=next_step,
                screenshots=[] if without_page_information else scraped_page.screenshots,
                system_prompt=task.workflow_system_prompt,
            )

            LOG.info(
                "Speculative extract-actions completed",
                sampling=True,
                current_step_id=current_step.step_id,
                synthetic_step_id=next_step.step_id,
            )

            metadata_copy = None
            if next_step.speculative_llm_metadata is not None:
                metadata_copy = next_step.speculative_llm_metadata.model_copy()
                next_step.speculative_llm_metadata = None
            next_step.is_speculative = False

            return SpeculativePlan(
                scraped_page=scraped_page,
                extract_action_prompt=extract_action_prompt,
                use_caching=use_caching,
                llm_json_response=llm_json_response,
                llm_metadata=metadata_copy,
                prompt_name=prompt_name,
            )
        except Exception:
            LOG.warning(
                "Failed to run speculative extract-actions",
                step_id=current_step.step_id,
                exc_info=True,
            )
            next_step.is_speculative = False
            return None

    async def _persist_speculative_llm_metadata(
        self,
        step: Step,
        metadata: SpeculativeLLMMetadata,
        *,
        screenshots: list[bytes] | None = None,
    ) -> None:
        if not metadata:
            return

        LOG.debug("Persisting speculative LLM metadata")

        _ctx = skyvern_context.current()
        if _ctx and not step.is_speculative:
            if screenshots:
                app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
                    step=step,
                    screenshots=screenshots,
                    artifact_type=ArtifactType.SCREENSHOT_LLM,
                )
            app.ARTIFACT_MANAGER.accumulate_llm_call_to_archive(
                step=step,
                prompt=metadata.prompt.encode("utf-8") if metadata.prompt else None,
                request=metadata.llm_request_json.encode("utf-8") if metadata.llm_request_json else None,
                response=metadata.llm_response_json.encode("utf-8") if metadata.llm_response_json else None,
                parsed_response=metadata.parsed_response_json.encode("utf-8")
                if metadata.parsed_response_json
                else None,
                rendered_response=metadata.rendered_response_json.encode("utf-8")
                if metadata.rendered_response_json
                else None,
            )
            return

        artifacts = []
        if metadata.prompt:
            artifacts.append(
                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                    data=metadata.prompt.encode("utf-8"),
                    artifact_type=ArtifactType.LLM_PROMPT,
                    screenshots=screenshots,
                    step=step,
                )
            )

        if metadata.llm_request_json:
            artifacts.append(
                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                    data=metadata.llm_request_json.encode("utf-8"),
                    artifact_type=ArtifactType.LLM_REQUEST,
                    step=step,
                )
            )

        if metadata.llm_response_json:
            artifacts.append(
                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                    data=metadata.llm_response_json.encode("utf-8"),
                    artifact_type=ArtifactType.LLM_RESPONSE,
                    step=step,
                )
            )

        if metadata.parsed_response_json:
            artifacts.append(
                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                    data=metadata.parsed_response_json.encode("utf-8"),
                    artifact_type=ArtifactType.LLM_RESPONSE_PARSED,
                    step=step,
                )
            )

        if metadata.rendered_response_json:
            artifacts.append(
                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                    data=metadata.rendered_response_json.encode("utf-8"),
                    artifact_type=ArtifactType.LLM_RESPONSE_RENDERED,
                    step=step,
                )
            )

        if artifacts:
            await app.ARTIFACT_MANAGER.bulk_create_artifacts(artifacts)

        step.speculative_llm_metadata = None

    def _schedule_discarded_plan_persist(
        self, next_step: Step, speculative_task: asyncio.Task[SpeculativePlan | None]
    ) -> None:
        persist_task = asyncio.create_task(
            self._persist_speculative_metadata_for_discarded_plan(
                next_step,
                speculative_task,
                cancel_step=True,
            ),
            name=f"persist_discarded_plan_{next_step.step_id}",
        )
        # The speculative call is already billed, so its cost write has to outlive this
        # branch. The module-level set keeps a strong reference (an unreferenced task can be
        # garbage collected mid-flight); the context registration is what clean_up_task
        # drains so the write also survives run teardown.
        _PENDING_DISCARDED_PLAN_PERSISTS.add(persist_task)
        persist_task.add_done_callback(_PENDING_DISCARDED_PLAN_PERSISTS.discard)
        if context := skyvern_context.current():
            context.pending_speculative_persist_tasks.append(persist_task)

    async def _persist_speculative_metadata_for_discarded_plan(
        self,
        step: Step,
        speculative_task: asyncio.Future[SpeculativePlan | None],
        *,
        cancel_step: bool = False,
    ) -> None:
        try:
            plan = await asyncio.shield(speculative_task)
        except CancelledError:
            LOG.debug(
                "Speculative extract-actions cancelled before metadata persistence",
                step_id=step.step_id,
            )
            step.is_speculative = False
            if cancel_step:
                await self._cancel_speculative_step(step)
            return
        except Exception:
            LOG.debug(
                "Speculative extract-actions failed before metadata persistence",
                step_id=step.step_id,
                exc_info=True,
            )
            step.is_speculative = False
            if cancel_step:
                await self._cancel_speculative_step(step)
            return

        if not plan or not plan.llm_metadata:
            step.is_speculative = False
            if cancel_step:
                await self._cancel_speculative_step(step)
            return

        try:
            await self._persist_speculative_llm_metadata(
                step,
                plan.llm_metadata,
            )
            step.is_speculative = False
            if cancel_step:
                await self._cancel_speculative_step(step)
        except Exception:
            LOG.warning(
                "Failed to persist speculative llm metadata for discarded plan",
                step_id=step.step_id,
                exc_info=True,
            )

    async def _cancel_speculative_step(self, step: Step) -> None:
        if step.status == StepStatus.canceled:
            return
        try:
            updated_step = await self.update_step(step, status=StepStatus.canceled)
            step.status = updated_step.status
            step.is_speculative = False
        except Exception:
            LOG.warning(
                "Failed to cancel speculative step",
                step_id=step.step_id,
                exc_info=True,
            )

    @traced(name="skyvern.agent.complete_verify")
    async def complete_verify(
        self,
        page: Page,
        scraped_page: ScrapedPage,
        task: Task,
        step: Step,
        *,
        verification_trigger: VerificationTrigger,
    ) -> CompleteVerifyResult:
        otel_trace.get_current_span().set_attribute("verification.trigger", verification_trigger)
        LOG.debug(
            "Checking if user goal is achieved after re-scraping the page",
            workflow_run_id=task.workflow_run_id,
        )
        scroll = True
        llm_key_override = task.llm_key
        if await service_utils.is_cua_task(task=task):
            scroll = False
            llm_key_override = None

        _ctx = skyvern_context.current()
        if _ctx:
            _ctx.scrape_trigger = "verification"
            _ctx.scrape_screenshots_consumed = bool(
                _ctx.llm_screenshots_enabled_for_prompt(retry_index=step.retry_index)
            )
        scraped_page_refreshed = await scraped_page.refresh(draw_boxes=False, scroll=scroll)

        # SKY-11295: verify MINI_GOAL_TEMPLATE-wrapped goals against the mini goal only —
        # passed verbatim, the verifier judges the big goal and under-claims to max-steps.
        unwrapped_goals = unwrap_goal_fields(
            task.navigation_goal,
            task.complete_criterion,
            task.terminate_criterion,
        )
        if unwrapped_goals.big_goal_context is not None:
            LOG.info(
                "Unwrapped mini-goal for completion verification",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
            )

        actions_and_results_str = ""
        # A step-scale mini goal is often action-phrased ("Click X"); once the page
        # navigates, page state alone can't certify it — wrapped goals verify with history.
        if task.include_action_history_in_verification or unwrapped_goals.big_goal_context is not None:
            # Evidence must be complete: the default 1-step window drops earlier actions of a
            # multi-step goal, making every-action verification unsatisfiable on 3+-step heals.
            full_run_window = task.max_steps_per_run or settings.MAX_STEPS_PER_RUN
            actions_and_results_str = await self._get_action_results(
                task, current_step=step, history_window=full_run_window
            )

        # Check if we should use the termination-aware prompt (experiment)
        use_termination_prompt = False
        try:
            distinct_id = task.workflow_run_id if task.workflow_run_id else task.task_id
            use_termination_prompt = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "USE_TERMINATION_AWARE_COMPLETE_VERIFICATION",
                distinct_id,
                properties={"organization_id": task.organization_id, "task_url": task.url},
            )
            if use_termination_prompt:
                LOG.info(
                    "Experiment enabled: using termination-aware complete verification prompt for file download block",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    organization_id=task.organization_id,
                    block_type="file_download",
                )
        except Exception as e:
            LOG.warning(
                "Failed to check USE_TERMINATION_AWARE_COMPLETE_VERIFICATION experiment; using legacy behavior",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                error=str(e),
            )

        # Select the appropriate template based on experiment
        template_name = "check-user-goal-with-termination" if use_termination_prompt else "check-user-goal"
        prompt_name = "check-user-goal-with-termination" if use_termination_prompt else "check-user-goal"

        slim_output = await get_slim_output_template_value(template_name)

        # complete_verify only needs the visual page state to
        # decide is_complete / is_terminate / continue — no element-id refs,
        # no new_elements_ids threading — so we also drop Skyvern IDs.
        _ctx = skyvern_context.current()
        lean_enabled = bool(_ctx and _ctx.enable_lean_element_tree)
        llm_screenshots_enabled = bool(_ctx and _ctx.llm_screenshots_enabled_for_prompt(retry_index=step.retry_index))
        submission_evidence = await app.AGENT_FUNCTION.page_submission_evidence(task=task)
        if submission_evidence:
            actions_and_results_str += "\n" + submission_evidence
        verification_pending_counts_as_account_created = (
            template_name == "check-user-goal" and await task_v1_gpt6_migration_enabled(task)
        )
        verification_prompt = load_prompt_with_elements(
            element_tree_builder=scraped_page_refreshed,
            prompt_engine=prompt_engine,
            template_name=template_name,
            navigation_goal=unwrapped_goals.navigation_goal,
            navigation_payload=task.navigation_payload,
            complete_criterion=unwrapped_goals.complete_criterion,
            complete_criterion_is_untrusted=bool(
                unwrapped_goals.complete_criterion and _ctx and _ctx.complete_criterion_is_untrusted
            ),
            terminate_criterion=unwrapped_goals.terminate_criterion,
            big_goal_context=unwrapped_goals.big_goal_context,
            action_history=actions_and_results_str,
            action_history_evidence=bool(actions_and_results_str),
            slim_output=slim_output,
            verification_pending_counts_as_account_created=verification_pending_counts_as_account_created,
            local_datetime=datetime.now(skyvern_context.ensure_context().tz_info).isoformat(),
            without_screenshots=not llm_screenshots_enabled,
            html_need_skyvern_attrs=False,
            lean_compress_long_href=lean_enabled,
            lean_compress_image_src=lean_enabled,
            lean_strip_url_query_strings=lean_enabled,
            lean_compress_nonnavigable_href=lean_enabled,
        )

        # This prompt is critical for our agent, we probably should use the primary LLM handler
        # but we're experimenting with using the dedicated check-user-goal handler
        use_check_user_goal_handler = False
        try:
            # Use task_id or workflow_run_id as distinct_id
            distinct_id = task.workflow_run_id if task.workflow_run_id else task.task_id
            use_check_user_goal_handler = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "USE_CHECK_USER_GOAL_HANDLER_FOR_VERIFICATION",
                distinct_id,
                properties={"organization_id": task.organization_id},
            )
            if use_check_user_goal_handler:
                LOG.info(
                    "Experiment enabled: using CHECK_USER_GOAL_LLM_API_HANDLER for complete verification",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    organization_id=task.organization_id,
                )
        except Exception as e:
            LOG.warning(
                "Failed to check USE_CHECK_USER_GOAL_HANDLER_FOR_VERIFICATION experiment; using legacy behavior",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                error=str(e),
            )

        if use_check_user_goal_handler:
            default_handler = get_org_aware_secondary_llm_api_handler(default=app.CHECK_USER_GOAL_LLM_API_HANDLER)
        else:
            default_handler = get_org_aware_primary_llm_api_handler(default=app.LLM_API_HANDLER)

        distinct_id_for_override = task.workflow_run_id if task.workflow_run_id else task.task_id
        default_handler = await resolve_check_user_goal_handler(
            distinct_id_for_override, task.organization_id, default_handler
        )
        llm_api_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(llm_key_override, default=default_handler)

        verification_result = await llm_api_handler(
            prompt=verification_prompt,
            step=step,
            screenshots=scraped_page_refreshed.screenshots,
            prompt_name=prompt_name,
            system_prompt=task.workflow_system_prompt,
        )
        result = CompleteVerifyResult.model_validate(verification_result)
        if result.is_complete:
            verification_status = VerificationStatus.complete
        elif result.is_terminate:
            verification_status = VerificationStatus.terminate
        else:
            verification_status = VerificationStatus.continue_step
        span = otel_trace.get_current_span()
        span.set_attribute("verification.status", verification_status.value)
        span.set_attribute("verification.template", template_name)
        span.set_attribute("verification.goal_unwrapped", unwrapped_goals.big_goal_context is not None)
        record_verification_span_attrs(span, result.thoughts)
        return result

    async def check_user_goal_complete(
        self,
        page: Page,
        scraped_page: ScrapedPage,
        task: Task,
        step: Step,
        *,
        verification_trigger: VerificationTrigger,
    ) -> CompleteAction | TerminateAction | None:
        try:
            verification_result = await self.complete_verify(
                page=page,
                scraped_page=scraped_page,
                task=task,
                step=step,
                verification_trigger=verification_trigger,
            )

            # Check if we should terminate instead of complete
            # Note: This requires the USE_TERMINATION_AWARE_COMPLETE_VERIFICATION experiment to be enabled
            if verification_result.is_terminate:
                LOG.warning(
                    "Periodic verification determined task should terminate (termination-aware experiment)",
                    workflow_run_id=task.workflow_run_id,
                    thoughts=verification_result.thoughts,
                    status=verification_result.status if verification_result.status else "legacy",
                )
                return TerminateAction(
                    reasoning=verification_result.thoughts,
                    failure_categories=verification_result.failure_categories or [],
                )

            # We don't want to return a complete action if the user goal is not achieved since we're checking at every step
            if not verification_result.is_complete:
                return None

            return CompleteAction(
                reasoning=verification_result.thoughts,
                data_extraction_goal=task.data_extraction_goal,
                verified=True,
            )

        except SkyvernException:
            # Expected transient failures (LLM response/scrape errors); the check re-runs next step.
            LOG.warning(
                "Failed to check user goal complete, skipping",
                workflow_run_id=task.workflow_run_id,
                exc_info=True,
            )
            return None
        except Exception:
            LOG.exception(
                "Failed to check user goal complete, skipping",
                workflow_run_id=task.workflow_run_id,
            )
            return None

    async def _sync_video_artifact_after_step(self, task: Task, browser_state: BrowserState | None) -> None:
        """Upload the current video snapshot once per step so in-progress recordings are visible.

        The video file is still open while recording, so this is a partial snapshot rather than a
        finalized recording. The authoritative final upload happens in cleanup_and_persist_task after
        the browser closes and Playwright writes the complete file.
        """
        if not browser_state:
            return
        try:
            snapshots = app.BROWSER_MANAGER.snapshot_recording_prefixes(
                browser_state=browser_state, task_id=task.task_id
            )
            if snapshots is None:
                # An artifact needs the remux/finalize (or first-registration) semantics owned by the
                # byte-based path; preserve it exactly rather than stream a partial prefix.
                video_artifacts = await app.BROWSER_MANAGER.get_video_artifacts(
                    task_id=task.task_id, browser_state=browser_state, finalize=False
                )
                for video_artifact in video_artifacts:
                    registered_video_path = video_artifact.video_path
                    if (
                        video_artifact.video_artifact_id
                        and registered_video_path
                        and not os.path.exists(registered_video_path)
                    ):
                        # Local file raced teardown: get_video_artifacts returned stale cached bytes.
                        # Writing them would clobber the newer streamed prefix (see cleanup_and_persist_task).
                        LOG.info(
                            "Registered recording path missing; preserving latest stored prefix",
                            task_id=task.task_id,
                            organization_id=task.organization_id,
                            video_artifact_id=video_artifact.video_artifact_id,
                            video_path=registered_video_path,
                        )
                        continue
                    # Mid-step fallback, not a terminal finalize: must not seal/supersede a queued prefix.
                    await app.ARTIFACT_MANAGER.update_artifact_data(
                        artifact_id=video_artifact.video_artifact_id,
                        organization_id=task.organization_id,
                        data=video_artifact.video_data,
                        supersede_queued_prefixes=False,
                    )
                return
            for snapshot in snapshots:
                await app.ARTIFACT_MANAGER.stream_artifact_prefix_from_path(
                    artifact_id=snapshot.video_artifact_id,
                    organization_id=task.organization_id,
                    path=snapshot.path,
                    length=snapshot.prefix_len,
                )
        except Exception:
            LOG.warning(
                "Failed to sync video artifact after step",
                task_id=task.task_id,
                organization_id=task.organization_id,
                exc_info=True,
            )

    @traced(name="skyvern.agent.record_artifacts_after_action")
    async def record_artifacts_after_action(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
        action: Action,
    ) -> None:
        _span = otel_trace.get_current_span()
        _span.set_attribute("action_type", str(action.action_type))
        _span.set_attribute("step_order", step.order if step else -1)

        working_page = await browser_state.get_working_page()
        # A desktop surface has no page: its screenshot is a fresh frame, and it has no DOM to capture.
        if not working_page and not isinstance(browser_state, SurfaceBrowserState):
            raise MissingBrowserStatePage(
                diagnostic=get_browser_state_diagnostic(browser_state),
                detected_at=datetime.now(UTC),
            )

        skyvern_frame: SkyvernFrame | None = None
        if working_page is not None:
            try:
                skyvern_frame = await SkyvernFrame.create_instance(
                    frame=working_page,
                    engine_selection=browser_state.engine_selection,
                )
                await skyvern_frame.safe_wait_for_animation_end(caller="post_action_artifact")
            except Exception:
                LOG.info("Failed to wait for animation end, ignore it", exc_info=True)

        context = skyvern_context.ensure_context()
        scrolling_number = context.max_screenshot_scrolls
        if scrolling_number is None:
            scrolling_number = DEFAULT_MAX_SCREENSHOT_SCROLLS

        if engine in CUA_ENGINES:
            scrolling_number = 0
        elif scrolling_number > 0 and skyvern_frame is not None:
            arm = transient_ui_capture_arm(context)
            if arm != "off":
                # Shadow-detect an open transient popup in control; only treatment suppresses the
                # scroll that would dismiss it (e.g. a portal date-picker popup) before the next step.
                # This post-action screenshot shares the per-run consecutive-suppression cap with the
                # agent-step scrape so a stale expanded trigger cannot pin captures at one viewport.
                popup_trigger = await skyvern_frame.get_open_aria_popup_trigger()
                _span.set_attribute("transient_ui_arm", arm)
                if popup_trigger is not None:
                    _span.set_attribute("transient_ui_detected", True)
                    emit_transient_ui_popup_telemetry(_span, popup_trigger)
                decision = decide_transient_ui_suppression(context, arm, detected=popup_trigger is not None)
                if decision.suppress:
                    scrolling_number = 0
                    _span.set_attribute("transient_ui_scroll_suppressed", True)
                elif decision.capped:
                    _span.set_attribute("transient_ui_suppression_capped", True)

        artifacts: list[BulkArtifactCreationRequest | None] = []
        screenshot_artifact_id: str | None = None
        try:
            # get current x, y position of the page
            x: int | None = None
            y: int | None = None
            try:
                x, y = await skyvern_frame.get_scroll_x_y() if skyvern_frame else (None, None)
                LOG.debug("Current x, y position of the page before taking screenshot", x=x, y=y)
            except Exception:
                LOG.warning("Failed to get current x, y position of the page", exc_info=True)

            try:
                screenshot = await browser_state.take_post_action_screenshot(
                    scrolling_number=scrolling_number,
                )
            except TimeoutError as e:
                # take_scrolling_screenshot raises the builtin TimeoutError when its capture deadline expires.
                # Converted here so a TimeoutError from the artifact write below still logs at error.
                raise SkyvernPageAnalysisTimeout("Timed out taking the post-action screenshot") from e
            # scroll back to the original x, y position of the page
            if skyvern_frame and x is not None and y is not None:
                await skyvern_frame.safe_scroll_to_x_y(x, y)
                LOG.debug("Scrolled back to the original x, y position of the page after taking screenshot", x=x, y=y)
            if (skyvern_frame and x is not None and y is not None) or isinstance(browser_state, SurfaceBrowserState):
                _ctx = skyvern_context.current()
                # step=None and speculative steps use the non-archive path.
                _bundled = bool(step and not step.is_speculative and _ctx)
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.agent.artifact.screenshot_action") as _ss_art_span:
                    apply_context_attrs(_ss_art_span)
                    _ss_art_span.set_attribute("screenshot_bytes", len(screenshot))
                    _ss_art_span.set_attribute("bundled", _bundled)
                    _ss_art_span.set_attribute("action_type", str(action.action_type))
                    if _bundled:
                        ids = app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
                            step=step,
                            screenshots=[screenshot],
                            artifact_type=ArtifactType.SCREENSHOT_ACTION,
                        )
                        if ids:
                            screenshot_artifact_id = ids[0]
                    else:
                        screenshot_request = await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                            data=screenshot,
                            artifact_type=ArtifactType.SCREENSHOT_ACTION,
                            step=step,
                        )
                        if screenshot_request:
                            artifacts.append(screenshot_request)
                            for artifact_data in screenshot_request.artifacts:
                                if artifact_data.artifact_model.artifact_type == ArtifactType.SCREENSHOT_ACTION:
                                    screenshot_artifact_id = artifact_data.artifact_model.artifact_id
                                    break
        except ScreenshotTargetClosed:
            # Teardown, browser death, or the site closing the tab. HTML capture below reads the same
            # dead target, so returning here avoids trading this for an ERROR from get_content().
            LOG.info("Skipping post-action artifacts because the browser target closed")
            return
        except SkyvernPageAnalysisTimeout:
            LOG.warning("Timed out taking the post-action screenshot, skipping it")
        except Exception:
            LOG.error(
                "Failed to record screenshot after action",
                exc_info=True,
            )

        html: str | None = None
        try:
            if skyvern_frame is None and working_page is not None:
                skyvern_frame = await SkyvernFrame.create_instance(
                    frame=working_page,
                    engine_selection=browser_state.engine_selection,
                )
            html = await skyvern_frame.get_content() if skyvern_frame is not None else None
        except (SkyvernPageAnalysisTimeout, TimeoutError):
            # get_content bounds frame.content() with asyncio.timeout, which raises the builtin TimeoutError.
            LOG.warning("Timed out reading the post-action html, skipping it")
        except Exception as e:
            if _is_transient_page_read_refusal(e):
                LOG.warning(
                    "Skipping the post-action html because the page closed or was mid-navigation",
                    error=str(e),
                    **exception_log_fields(e),
                )
            else:
                LOG.exception("Failed to read the post-action html")

        if html is not None:
            try:
                _ctx = skyvern_context.current()
                # Encode once to fix the html_bytes char-vs-byte mismatch and avoid a
                # second pass through html.encode() in the chosen branch.
                html_bytes = html.encode("utf-8")
                _bundled = bool(step and not step.is_speculative and _ctx)
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.agent.artifact.html_action") as _html_art_span:
                    apply_context_attrs(_html_art_span)
                    _html_art_span.set_attribute("html_bytes", len(html_bytes))
                    _html_art_span.set_attribute("bundled", _bundled)
                    if _bundled:
                        app.ARTIFACT_MANAGER.accumulate_action_html_to_archive(step=step, html_action=html_bytes)
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=html_bytes,
                                artifact_type=ArtifactType.HTML_ACTION,
                                step=step,
                            )
                        )
            except Exception:
                LOG.exception("Failed to record html after action")

        if artifacts:
            _tracer = otel_trace.get_tracer("skyvern")
            with traced_span(_tracer, "skyvern.agent.artifact.bulk_create") as _bulk_span:
                apply_context_attrs(_bulk_span)
                # Count underlying artifacts (main + screenshots per request), not request wrappers.
                _bulk_span.set_attribute("artifact_count", sum(len(a.artifacts) for a in artifacts if a is not None))
                try:
                    await app.ARTIFACT_MANAGER.bulk_create_artifacts(artifacts)
                except Exception:
                    LOG.warning("Failed to bulk create artifacts after action", exc_info=True)

        if screenshot_artifact_id and action.action_id and action.organization_id:
            action.screenshot_artifact_id = screenshot_artifact_id
            _ctx = skyvern_context.current()
            if step and _ctx:
                # Defer the DB write until _flush_step_archive so the artifact row
                # exists before the action row references it.
                app.ARTIFACT_MANAGER.queue_action_screenshot_update(
                    step=step,
                    organization_id=action.organization_id,
                    action_id=action.action_id,
                    artifact_id=screenshot_artifact_id,
                )
            else:
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.agent.artifact.update_action_screenshot_fk") as _fk_span:
                    apply_context_attrs(_fk_span)
                    try:
                        await app.DATABASE.artifacts.update_action_screenshot_artifact_id(
                            organization_id=action.organization_id,
                            action_id=action.action_id,
                            screenshot_artifact_id=screenshot_artifact_id,
                        )
                    except Exception:
                        LOG.warning(
                            "Failed to update action with screenshot artifact id",
                            action_id=action.action_id,
                            screenshot_artifact_id=screenshot_artifact_id,
                            exc_info=True,
                        )

    async def initialize_execution_state(
        self,
        task: Task,
        step: Step,
        workflow_run: WorkflowRun | None = None,
        browser_session_id: str | None = None,
        pre_resolved_browser_state: BrowserState | None = None,
        *,
        engine: RunEngine,
        on_starting_page: Callable[[StartingPage], None] | None = None,
    ) -> tuple[Step, BrowserState, DetailedAgentStepOutput]:
        detailed_output = DetailedAgentStepOutput(
            scraped_page=None,
            extract_action_prompt=None,
            llm_response=None,
            actions=None,
            action_results=None,
            actions_and_results=None,
            step_exception=None,
        )
        # Asked before any browser exists, on every engine: a targeted run that is not bound in this process is
        # refused here by the hook. A bound run's computer_use block acts on the surface; any other step gets the
        # machine's browser, which browser creation enforces for a targeted run.
        surface = await _computer_surface(task)
        if surface is not None and engine in CUA_ENGINES:
            return step, cast(BrowserState, SurfaceBrowserState(surface)), detailed_output
        navigated_state: BrowserState | None = None
        failed_start: FailedToNavigateToUrl | None = None

        def before_navigation(state: BrowserState) -> None:
            nonlocal navigated_state
            navigated_state = state

        def keep_failed_start(error: FailedToNavigateToUrl) -> None:
            nonlocal failed_start
            failed_start = error

        if pre_resolved_browser_state is not None:
            browser_state = pre_resolved_browser_state
            # An inherited browser_state was NOT navigated to this task's url here, so its
            # last_navigation_error belongs to an earlier navigation, not this task's starting URL.
            # Clear it so Task V3 never reports that status as this run's starting page.
            browser_state.last_navigation_error = None
        elif workflow_run:
            browser_state = await app.BROWSER_MANAGER.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url=task.url,
                browser_session_id=browser_session_id,
                browser_profile_id=workflow_run.browser_profile_id,
            )
        else:
            browser_state = await app.BROWSER_MANAGER.get_or_create_for_task(
                task=task,
                browser_session_id=browser_session_id,
                before_navigation=before_navigation if task.url and engine not in CUA_ENGINES else None,
                on_failed_start=keep_failed_start if on_starting_page is not None else None,
            )
        if navigated_state is not None and navigated_state is browser_state:
            detailed_output.start_url_site_error = StartUrlSiteError.from_browser(browser_state)
            if on_starting_page is not None:
                starting_page = (
                    StartingPage(error=failed_start)
                    if failed_start is not None
                    else StartingPage.from_response(navigated_state.last_navigation_error)
                )
                if starting_page is not None:
                    on_starting_page(starting_page)
        # Every way a step can acquire a browser converges here, including a caller-supplied one.
        fail_step_if_browser_already_gone(task=task, step=step, browser_state=browser_state)
        # Initialize video artifact for the task here, afterwards it'll only get updated.
        # The recording file is still open here, so skip the ffmpeg remux — matches the
        # per-step sync path; the finalized upload happens in cleanup_and_persist_task.
        if browser_state and browser_state.browser_artifacts:
            # Only read recording bytes to register a not-yet-tracked recording: the empty/initial
            # list (first registration, incl. vendor/CDP browsers whose recordings attach later) or a
            # later popup/new-page recording that still lacks an id. Once every tracked recording is
            # registered, the per-step streaming sync path grows it without re-reading the whole
            # (growing) file here every step.
            tracked_video_artifacts = browser_state.browser_artifacts.video_artifacts
            if not tracked_video_artifacts or any(
                not video_artifact.video_artifact_id for video_artifact in tracked_video_artifacts
            ):
                video_artifacts = await app.BROWSER_MANAGER.get_video_artifacts(
                    task_id=task.task_id, browser_state=browser_state, finalize=False
                )
                for idx, video_artifact in enumerate(video_artifacts):
                    if video_artifact.video_artifact_id:
                        continue
                    if video_artifact.video_file_extension:
                        # Seed the first-step RECORDING artifact with the real container (mp4 for the
                        # whole-display recorder) so its uri matches the bytes from step 0 and per-step
                        # prefixes/terminal finalize address the same .mp4 key (SKY-15466). Playwright
                        # per-page recordings leave it None and keep their .webm default.
                        video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=step,
                            artifact_type=ArtifactType.RECORDING,
                            data=video_artifact.video_data,
                            file_extension=video_artifact.video_file_extension,
                        )
                    else:
                        video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=step,
                            artifact_type=ArtifactType.RECORDING,
                            data=video_artifact.video_data,
                        )
                    video_artifacts[idx].video_artifact_id = video_artifact_id
                app.BROWSER_MANAGER.set_video_artifact_for_task(task, video_artifacts)

        return step, browser_state, detailed_output

    async def _scrape_with_type(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        scrape_type: ScrapeType,
        engine: RunEngine,
        navigation_deadline: float | None = None,
        support_empty_page: bool = False,
    ) -> ScrapedPage:
        if engine in CUA_ENGINES and (surface := await _computer_surface(task)) is not None:
            scraped_page = await surface.get_frame()
            scraped_page._support_empty_page = support_empty_page
            return scraped_page

        if scrape_type == ScrapeType.NORMAL:
            pass

        elif scrape_type == ScrapeType.STOPLOADING:
            LOG.info("Try to stop loading the page before scraping")
            await browser_state.stop_page_loading()
        elif scrape_type == ScrapeType.RELOAD:
            # The NORMAL rungs only wait for a navigation the browser had already reported when they checked; one
            # reported later is still in flight here, and reloading would cancel it.
            if navigation_deadline is not None and (page := await browser_state.get_working_page()) is not None:
                await browser_state.wait_for_main_frame_navigation(page, navigation_deadline)
            LOG.info("Try to reload the page before scraping")
            await browser_state.reload_page(degradation=True)

        max_screenshot_number = settings.MAX_NUM_SCREENSHOTS
        # DEPRECATED: visual bounding box overlays are no longer rendered during scraping.
        # ``draw_boxes`` is wired through the scrape pipeline as False; the overlay helpers
        # are retained briefly for backwards compatibility and scheduled for removal.
        draw_boxes = False
        scroll = True
        if engine in CUA_ENGINES:
            max_screenshot_number = 1
            scroll = False

        scrape = browser_state.scrape_website(
            url=task.url,
            cleanup_element_tree=app.AGENT_FUNCTION.cleanup_element_tree_factory(
                task=task,
                step=step,
                engine_selection=browser_state.engine_selection,
            ),
            scrape_exclude=app.scrape_exclude,
            max_screenshot_number=max_screenshot_number,
            draw_boxes=draw_boxes,
            scroll=scroll,
            # Only this agent-step scrape opts into transient-UI scroll suppression (SKY-12735);
            # verification / extraction / error-detection scrapes keep legacy scrolling.
            allow_transient_ui_suppression=True,
            support_empty_page=support_empty_page,
            navigation_deadline=navigation_deadline,
        )
        scraped_page = (
            await BrowserComputerSurface(capture=lambda: scrape).get_frame() if engine in CUA_ENGINES else await scrape
        )
        scraped_page._support_empty_page = support_empty_page
        return scraped_page

    async def _watch_session_downloads(self, task: Task, browser_state: BrowserState) -> SessionDownloadWatch | None:
        run_id = resolve_run_download_id(
            skyvern_context.current(), fallback_run_id=task.workflow_run_id or task.task_id
        )
        if (
            not (task.browser_session_id and task.organization_id and run_id)
            or browser_state.browser_artifacts.download_binding is not DownloadBinding.CELL_SESSION
        ):
            return None
        watch = SessionDownloadWatch(task.organization_id, task.browser_session_id, run_id)
        await watch.start()
        return watch

    async def navigate_to_block_url(
        self,
        task: Task,
        step: Step,
        task_block: BaseTaskBlock,
        browser_state: BrowserState,
        page: Page,
        url: str,
        *,
        wait_until: Literal["load", "domcontentloaded", "commit"],
        browser_session_id: str | None,
        close_browser_on_completion: bool,
        hand_to_agent: bool,
    ) -> bool | StartUrlDownload | StartUrlSiteError:
        """Open a task block's start URL. When the URL is a file, returns True once its download completed the
        task, or, with `hand_to_agent`, the started download for the Task V3 agent to wait on and judge."""

        async def navigate() -> Literal[False] | StartUrlSiteError:
            await browser_state.navigate_to_url(page=page, url=url, wait_until=wait_until)
            return StartUrlSiteError.from_browser(browser_state) or False

        if not (task_block.complete_on_download and task.workflow_run_id):
            return await navigate()

        context = skyvern_context.current()
        download_id = resolve_run_download_id(context, fallback_run_id=task.workflow_run_id)
        attempt_started_at = await get_download_retry_started_at(task.organization_id, download_id)
        # Taken before the navigation: once the download starts, its own partial file would hide it from the diff.
        list_files_before = list_files_in_directory(
            get_path_for_workflow_download_directory(download_id), attempt_started_at=attempt_started_at
        )
        if task.browser_session_id:
            list_files_before += await app.STORAGE.list_downloaded_files_in_browser_session(
                organization_id=task.organization_id, browser_session_id=task.browser_session_id
            )
            list_files_before += await app.STORAGE.list_downloading_files_in_browser_session(
                organization_id=task.organization_id, browser_session_id=task.browser_session_id
            )
        # An earlier download still in flight must not be credited to this navigation once it settles.
        list_files_before += [
            normalize_download_identity(path) for path in list_files_before if path.endswith(BROWSER_DOWNLOADING_SUFFIX)
        ]
        tally_before = download_tally_for_context(browser_state.browser_context)
        session_downloads = await self._watch_session_downloads(task, browser_state)
        if hand_to_agent:
            try:
                return await navigate()
            except NavigationStartedDownload:
                # The loop waits for the file, offers a held candidate, and reports a failed save from these baselines.
                LOG.info("Start URL started a download; the agent waits on it", task_id=task.task_id)
                return StartUrlDownload(
                    baseline=list_files_before, tally_before=tally_before, session_downloads=session_downloads
                )
        download_failures: list[str] = []

        async def _download_failed_or_run_stopped() -> bool:
            tally = download_tally_for_context(browser_state.browser_context)
            if tally is not None and tally_before is not None and tally.generation == tally_before.generation:
                download_failures[:] = [
                    reason
                    for reason, count in tally.unsolicited_failures.items()
                    if count > tally_before.unsolicited_failures.get(reason, 0)
                ]
            # Failure counts are per browser context: another download failing must not end this one's wait.
            if download_failures and not (tally is not None and tally.pending):
                return True
            if session_downloads is not None and any(
                download.refusal for download in deciding_downloads(await session_downloads.read())
            ):
                return True
            return await self._task_run_stopped(task)

        try:
            return await navigate()
        except NavigationStartedDownload as navigation_error:
            landed = await self._observe_claimed_download_within_grace(
                task,
                task_block,
                remaining=task_block.download_timeout or BROWSER_DOWNLOAD_TIMEOUT,
                list_files_before=list_files_before,
                attempt_started_at=attempt_started_at,
                should_stop=_download_failed_or_run_stopped,
            )
            if not landed:
                if await self._task_run_stopped(task):
                    # Leave a canceled or timed-out run to execute_step, which records it as such.
                    return False
                if download_failures:
                    reasons = "; ".join(
                        _describe_download_failure(reason) for reason in dict.fromkeys(download_failures)
                    )
                    raise StartUrlDownloadFailed(
                        url=navigation_error.url,
                        error_message=f"The start URL began a file download that was not saved: {reasons}",
                    ) from None
                for download in deciding_downloads(await session_downloads.read()) if session_downloads else ():
                    raise StartUrlDownloadFailed(
                        url=navigation_error.url, error_message=download.refusal or download.unfinished_reason
                    ) from None
                raise navigation_error
            try:
                await app.AGENT_FUNCTION.validate_step_execution(task, step)
            except Exception:
                # Leave the refusal to execute_step, which runs the same check and fails the step properly.
                return False
            if await self._task_run_stopped(task):
                return False
            recorded_downloads: list[str] = []
            rejected_downloads: list[str] = []
            new_files = await self._finalize_downloaded_files_for_task(
                task,
                organization_id=task.organization_id,
                download_suffix=task_block.download_suffix,
                list_files_before=list_files_before,
                randomize_if_missing=True,
                attempt_started_at=attempt_started_at,
                recorded_into=recorded_downloads,
                rejected_into=rejected_downloads,
            )
            if not (new_files or rejected_downloads):
                raise navigation_error

        LOG.info(
            "Task marked as completed due to download from its start URL", task_id=task.task_id, new_files=new_files
        )
        last_step = await self.update_step(
            step, status=StepStatus.completed, is_last=True, output=AgentStepOutput(action_results=[])
        )
        try:
            await app.AGENT_FUNCTION.post_step_execution(task, last_step)
        except Exception:
            LOG.warning("Post-step hook failed after a start URL download", task_id=task.task_id, exc_info=True)
        await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
        await self.clean_up_task(
            task=task,
            last_step=last_step,
            close_browser_on_completion=close_browser_on_completion,
            browser_session_id=browser_session_id,
            download_completion_pending=True,
            completion_extracted_information=task.extracted_information,
            download_rejections=rejected_downloads,
            download_completion_files=recorded_downloads,
        )
        return True

    async def _observe_claimed_download_within_grace(
        self,
        task: Task,
        task_block: BaseTaskBlock | None,
        *,
        remaining: float,
        list_files_before: list[str],
        attempt_started_at: datetime | None,
        observe_session: bool = True,
        allow_new_file_credit: bool = True,
        should_stop: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Read-only bounded observation of real download file state for a claimed dead-blank page.

        Returns True as soon as a NEW final (completed) file appears since the pre-step baseline within
        the remaining budget -- covering a download that lands directly as a final file (no
        ``.crdownload``), one that settles from an in-flight ``.crdownload``, and one that lands only in
        persistent browser-session storage. The local run dir and browser-session storage are unioned to
        mirror the authoritative credit seam. Reuses the existing cancellable in-flight waiter for the
        partial case. Never renames/finalizes (the single authoritative finalize stays at the
        complete-on-download credit seam) and never polls the claim. Returns False when the budget
        elapses with nothing credited.

        ``observe_session`` gates the browser-session union: a claim whose baseline was NOT built with a
        session listing (the v4 false-click path, which must not do remote listings) passes False, so a
        session-only file cannot be miscredited to it -- there is no session reference to tell a genuinely
        new file from one an earlier action already produced.

        ``allow_new_file_credit`` False suppresses the new-completed-file early return (a same-action
        sibling delta popup in a non-complete block: a new file cannot be attributed to it over a
        sibling). The bounded in-flight settle still runs so the page's OWN download can complete, but the
        observer waits its full grace and returns False rather than closing early on a sibling's file.
        """
        context = skyvern_context.current()
        if context is None:
            return False
        # A workflow-less standalone task keys its download dir by task_id; resolve exactly as the
        # authoritative credit seam does (``workflow_run_id or task_id``) so such a task is still observed.
        download_id = resolve_run_download_id(context, fallback_run_id=task.workflow_run_id or task.task_id)
        if not download_id:
            return False
        download_dir = get_path_for_workflow_download_directory(download_id)
        # Normalize the baseline so an earlier download still in-flight at claim time (``<final>.crdownload``
        # or the interceptor's ``<final>.<32-hex>.crdownload``) collapses to its settled ``<final>`` identity;
        # otherwise it would read as a brand-new arrival once it settles during the grace and miscredit this
        # page. Same normalization the v4 false-click path uses.
        baseline = {normalize_download_identity(path) for path in list_files_before}

        async def _bounded_session_read(lister: Callable[..., Awaitable[list[str]]]) -> list[str]:
            # Bound every remote session read by the remaining per-Page grace: a stalled storage call must
            # never hold the step past the download deadline. An exhausted budget skips the read entirely
            # (no unbounded read even on the pre-deadline first pass); a read that overruns OR fails yields
            # no observation -- an empty result, so the bounded wait, expiry, exact-claim release, and
            # recovery still happen (never credit, never release early; the loop's deadline check owns
            # expiry). A listing error must not escape to the caller's broad catch and re-raise the blank
            # failure. CancelledError (BaseException) is not caught and always propagates.
            budget = deadline - time.monotonic()
            if budget <= 0:
                return []
            try:
                return await asyncio.wait_for(
                    lister(organization_id=task.organization_id, browser_session_id=task.browser_session_id),
                    timeout=budget,
                )
            except Exception:
                return []

        async def _new_final_file_present() -> bool:
            files = list_files_in_directory(download_dir, attempt_started_at=attempt_started_at)
            if observe_session and task.browser_session_id:
                # A persistent-session download can land ONLY in session storage; mirror the credit
                # seam's local+session union so it is not missed through the grace. Only for claims whose
                # baseline was session-aware (never the local-only v4 false-click claim).
                session_files = await _bounded_session_read(app.STORAGE.list_downloaded_files_in_browser_session)
                budget = deadline - time.monotonic()
                if any(is_browser_cell_download_uri(file) for file in session_files):
                    unconfirmed_files = [file for file in session_files if not is_browser_cell_download_uri(file)]
                    if task.organization_id and budget > 0:
                        try:
                            session_files, _ = await asyncio.wait_for(
                                scope_session_downloads(
                                    session_files,
                                    organization_id=task.organization_id,
                                    browser_session_id=task.browser_session_id,
                                    run_id=download_id,
                                    attempt_started_at=attempt_started_at,
                                ),
                                timeout=budget,
                            )
                        except TimeoutError:
                            session_files = unconfirmed_files
                    else:
                        session_files = unconfirmed_files
                files += session_files
            return any(Path(path).suffix != BROWSER_DOWNLOADING_SUFFIX for path in new_downloads(files, baseline))

        async def _in_flight_present() -> bool:
            if list_downloading_files_in_directory(download_dir, attempt_started_at=attempt_started_at):
                return True
            if observe_session and task.browser_session_id:
                return bool(await _bounded_session_read(app.STORAGE.list_downloading_files_in_browser_session))
            return False

        deadline = time.monotonic() + max(0.0, remaining)
        while True:
            if allow_new_file_credit and await _new_final_file_present():
                return True
            now = time.monotonic()
            if now >= deadline or (should_stop is not None and await should_stop()):
                return False
            if task_block is not None and await _in_flight_present():
                # An in-flight download (local .crdownload or a browser-session partial) exists: reuse the
                # cancellable settle machinery, then re-check for the file. The whole nested call is bounded
                # by the remaining per-Page grace -- not just its internal wait -- because its own
                # browser-session listing runs BEFORE that internal cap, so a stalled remote read there
                # could otherwise hold the step past the deadline. A legitimate settle that fits inside the
                # budget still returns before this bound fires (never truncated); a bound hit is treated as
                # no settle. The nested waiter also does its OWN session listing, so contain any ordinary
                # error from it (not just the timeout) as no settle for this iteration -- otherwise it would
                # escape to the caller's broad catch and re-raise the blank failure instead of observing to
                # expiry and releasing the claim. No credit, no early release; CancelledError still propagates.
                budget = deadline - time.monotonic()
                if budget > 0:
                    try:
                        await asyncio.wait_for(
                            self._wait_for_in_flight_downloads(
                                task,
                                task_block,
                                task.organization_id,
                                timeout_cap=budget,
                                attempt_started_at=attempt_started_at,
                                should_cancel=should_stop,
                            ),
                            timeout=budget,
                        )
                    except Exception:
                        pass
                if allow_new_file_credit and await _new_final_file_present():
                    return True
                # A .crdownload may be abandoned with no final file; keep observing until the budget.
            await asyncio.sleep(min(_CLAIMED_DOWNLOAD_GRACE_POLL_SECONDS, max(0.0, deadline - time.monotonic())))

    async def _empty_page_recovery_plan(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        task_block: BaseTaskBlock | None = None,
        attempt_started_at: datetime | None = None,
        list_files_before: list[str] | None = None,
    ) -> list[Action] | None:
        """Fail-closed eligibility for dead-blank recovery.

        Returns a single internal-recovery ClosePageAction when the current working page is a dead
        blank, a usable http/https survivor exists, and the per-task attempt cap is not reached. Any
        uncertainty (or exception) returns None so the caller re-raises the original blank exception and
        reproduces main's terminal behavior exactly.

        A dead blank that still holds a download-popup claim is not vetoed forever: it is given a
        bounded chance (its own remaining budget from reservation creation) for the download to settle,
        observed via real file state. On credit in a complete-on-download block, returns ``[]`` so the
        single authoritative credit seam finalizes and completes the task; otherwise (grace elapsed with
        no credit, or a non-complete-on-download block) the exact page is released from both reservation
        registries and recovery proceeds.
        """
        try:
            context = skyvern_context.current()
            page = await browser_state.get_working_page()
            if context is None or page is None or not page_is_dead_blank(page):
                return None
            had_claim = context.has_download_popup_claim(task.task_id, page)
            if had_claim:
                grace = (
                    (task_block.download_timeout if task_block is not None else None)
                    or task.download_timeout
                    or BROWSER_DOWNLOAD_TIMEOUT
                )
                # Anchor the recovery-observation grace to THIS first eligible observation (first-wins per
                # exact Page), not to claim creation: the handler's own post-click wait already spent its
                # separate budget, so a silent/late final file still gets ~one full grace here. Re-entry or
                # cancellation reuses the same anchor (never restarts it); siblings are independent; a later
                # recovery call consumes the remaining budget.
                now = time.monotonic()
                context.anchor_download_popup_recovery_grace(task.task_id, page, now)
                remaining = context.remaining_download_popup_grace(task.task_id, page, grace, now)
                if remaining is None:
                    remaining = grace  # defensive; the anchor above guarantees a value
                # Observe against THIS exact page's own baseline (files present when its claim was created)
                # unioned with the block baseline, so a file that landed for an earlier action/sibling
                # before this page's claim is never miscredited to it. Falls back to the block baseline
                # when no page snapshot was anchored.
                page_baseline = context.download_popup_claim_baseline_for(task.task_id, page)
                observation_baseline = list(list_files_before or [])
                if page_baseline is not None:
                    observation_baseline = list({*observation_baseline, *page_baseline})
                # Union the augmented session baseline (every session observation across re-records): the
                # event-recorded popup anchored a stale pre-action session snapshot, but the action-finally
                # resnapshot augmented it, so an earlier action's session file that settled before this
                # popup's mint is baselined out rather than miscredited as new.
                session_page_baseline = context.download_popup_claim_session_baseline_for(task.task_id, page)
                if session_page_baseline is not None:
                    observation_baseline = list({*observation_baseline, *session_page_baseline})
                # Only union session files into the observation for a claim whose baseline was built with a
                # session listing. A v4 false-click claim (local-only baseline, no remote listing) would
                # otherwise see an earlier action's session-only file as new and be miscredited.
                observe_session = context.download_popup_claim_session_was_observed(task.task_id, page)
                complete_on_download = bool(
                    task_block is not None and task_block.complete_on_download and task.workflow_run_id
                )
                # A same-action sibling delta popup owns no file unambiguously: outside the complete seam
                # (where the first download completes the task by design), do not early-credit-and-close it
                # on a new file that could be a sibling's -- wait its full grace so its own in-flight
                # download can settle first, rather than cancelling it. A lone popup keeps the fast credit.
                allow_new_file_credit = complete_on_download or not context.download_popup_claim_has_delta_siblings(
                    task.task_id, page
                )
                credited = await self._observe_claimed_download_within_grace(
                    task,
                    task_block,
                    remaining=remaining,
                    list_files_before=observation_baseline,
                    attempt_started_at=attempt_started_at,
                    observe_session=observe_session,
                    allow_new_file_credit=allow_new_file_credit,
                )
                if credited and complete_on_download:
                    # Zero actions: agent_step persists a completed step and execute_step's
                    # complete-on-download seam performs the single finalize -> closes the exact claimed
                    # popups and completes the task. No recovery attempt is consumed.
                    return []
                # No credit (or a non-complete-on-download block): the download had its full bounded
                # budget. The grace wait is a TOCTOU window, so revalidate BEFORE any mutation that the
                # SAME exact Page is still the working dead blank and still owns the claim (it may have
                # been adopted/replaced/credited while waiting). Fail closed with the claim intact
                # otherwise -- a premature release would strand a late download with no claim for terminal
                # cleanup to settle. The exact claim is released only once recovery is committed, below.
                revalidated = await browser_state.get_working_page()
                if (
                    revalidated is not page
                    or not page_is_dead_blank(page)
                    or not context.has_download_popup_claim(task.task_id, page)
                ):
                    return None
            # Recovery eligibility is checked in full BEFORE releasing the exact claim: no survivor or an
            # exhausted attempt cap returns None with all claim / late-candidate / baseline / anchor
            # ownership intact, so terminal cleanup can still settle a late download under the original claim.
            pages = await browser_state.list_valid_pages(max_pages=0)
            if not any(p is not page and page_is_http_survivor(p) for p in pages):
                return None
            attempts = context.empty_page_recovery_attempts.get(task.task_id, 0)
            if attempts >= EMPTY_PAGE_RECOVERY_MAX_ATTEMPTS:
                return None
            # Eligibility confirmed -> now release ONLY this exact Page's claim (never a sibling) and
            # commit the recovery attempt.
            if had_claim:
                context.release_download_popup_claim(task.task_id, page)
            context.empty_page_recovery_attempts[task.task_id] = attempts + 1
            context.empty_page_recovery_step_id = step.step_id
            # A pending reload must not substitute for the close inside the action loop.
            context.refresh_working_page = False
            LOG.info(
                "Empty-page recovery: closing dead blank working page to fall back to a survivor",
                task_id=task.task_id,
                step_id=step.step_id,
                attempt=attempts + 1,
            )
            return [
                ClosePageAction(
                    is_internal_recovery=True,
                    reasoning="Recovering from a dead blank working page by closing it.",
                    organization_id=task.organization_id,
                    task_id=task.task_id,
                    step_id=step.step_id,
                    step_order=step.order,
                    action_order=0,
                )
            ]
        except Exception:
            LOG.warning(
                "Empty-page recovery plan failed; falling through to terminal handling",
                exc_info=True,
                task_id=task.task_id,
                step_id=step.step_id,
            )
            return None

    @traced(name="skyvern.agent.scrape_and_prompt", role="wrapper")
    async def build_and_record_step_prompt(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        engine: RunEngine,
        *,
        persist_artifacts: bool = True,
        support_empty_page: bool = False,
    ) -> StepPromptResult:
        _scrape_span = otel_trace.get_current_span()
        _scrape_span.set_attribute("engine", str(engine))
        _scrape_span.set_attribute("pre_scraped", False)
        if task.url:
            _scrape_span.set_attribute("page_url", strip_query_params(task.url))
        # Check if we have pre-scraped data from parallel verification optimization
        context = skyvern_context.current()
        scraped_page: ScrapedPage | None = None

        if (
            context
            and context.next_step_pre_scraped_data
            and context.next_step_pre_scraped_data.get("step_id") == step.step_id
        ):
            scraped_page = context.next_step_pre_scraped_data.get("scraped_page")
            if scraped_page:
                timestamp = context.next_step_pre_scraped_data.get("timestamp")
                age_seconds = (datetime.now(UTC) - timestamp).total_seconds() if timestamp else 0
                LOG.info(
                    "Using pre-scraped data from parallel verification optimization",
                    step_id=step.step_id,
                    num_elements=len(scraped_page.elements),
                    age_seconds=age_seconds,
                )
                _scrape_span.set_attribute("pre_scraped", True)
                # Clear the cached data
                context.next_step_pre_scraped_data = None

        # If we don't have pre-scraped data, scrape normally
        if scraped_page is None:
            if context:
                context.enable_lean_element_tree = True
                await resolve_transient_ui_capture_arm(context)

            # start the async tasks while running scrape_website
            if engine not in CUA_ENGINES:
                self.async_operation_pool.run_operation(task.task_id, AgentPhase.scrape)

            if context:
                context.scrape_trigger = "step_body"
                context.scrape_screenshots_consumed = bool(
                    context.llm_screenshots_enabled_for_prompt(retry_index=step.retry_index)
                )

            extract_action_prompt = ""
            use_caching = False
            # Probed between steps, not inside the ladder below: the ladder's RELOAD rung is what
            # rescues a page whose own JS wedged the renderer, so it keeps every attempt it has.
            if context and context.browser_health.is_degraded:
                consecutive_timeouts = context.browser_health.consecutive_timeouts
                stuck_operations = context.browser_health.describe_stuck_operations()
                stall_diagnostics: dict[str, Any] = {
                    **context.browser_health.stall_fields(),
                    "renderer_metrics": "cancelled",
                }
                try:
                    stall_diagnostics |= await collect_degraded_browser_diagnostics(browser_state)
                finally:
                    with contained_effect("stalled-browser guard log", task_id=task.task_id):
                        LOG.error(
                            "Browser session stopped responding; failing the run instead of starting another step",
                            consecutive_timeouts=consecutive_timeouts,
                            stuck_operations=stuck_operations,
                            step_order=step.order,
                            step_retry=step.retry_index,
                            url=task.url,
                            **stall_diagnostics,
                        )
                raise BrowserSessionDegraded(
                    consecutive_timeouts=consecutive_timeouts,
                    stuck_operations=stuck_operations,
                )
            blank_page_error: ScrapingFailedBlankPage | None = None
            # One budget for the whole ladder: a scrape waits for an in-flight page navigation instead of
            # timing out against it, and no later rung or replacement navigation gets a budget of its own.
            navigation_deadline = time.monotonic() + settings.BROWSER_LOADING_TIMEOUT_MS / 1000
            for idx, scrape_type in enumerate(SCRAPE_TYPE_ORDER):
                try:
                    scraped_page = await self._scrape_with_type(
                        task=task,
                        step=step,
                        browser_state=browser_state,
                        scrape_type=scrape_type,
                        engine=engine,
                        navigation_deadline=navigation_deadline,
                        support_empty_page=support_empty_page,
                    )
                    break
                except (FailedToTakeScreenshot, ScrapingFailed, FailedToReloadPage) as e:
                    # A later rung reloading the uncommitted blank page can fail with
                    # FailedToReloadPage; remember the blank evidence so exhaustion surfaces it
                    # instead, keeping the recovery-eligible signature intact.
                    if isinstance(e, ScrapingFailedBlankPage):
                        blank_page_error = e
                    if idx < len(SCRAPE_TYPE_ORDER) - 1:
                        LOG.warning(
                            "Scrape attempt failed, will retry with next strategy",
                            attempt=idx + 1,
                            scrape_type=scrape_type.value if hasattr(scrape_type, "value") else str(scrape_type),
                            error_type=e.__class__.__name__,
                            url=task.url,
                        )
                        continue
                    if isinstance(e, ScreenshotTargetClosed):
                        LOG.warning(
                            "All scrape attempts failed because the browser target closed",
                            total_attempts=len(SCRAPE_TYPE_ORDER),
                            url=task.url,
                            step_order=step.order,
                            step_retry=step.retry_index,
                            **browser_state.runtime_event_context.browser_dimension_fields(),
                        )
                        raise e
                    # Warning, not error: every caller re-records this with a traceback. agent_step
                    # logs it at error and fails the step, execute_step turns ScrapingFailed into a
                    # run failure_reason, and the speculative prefetch swallows it at warning.
                    LOG.warning(
                        "All scrape attempts failed",
                        total_attempts=len(SCRAPE_TYPE_ORDER),
                        error_type=e.__class__.__name__,
                        url=task.url,
                        step_order=step.order,
                        step_retry=step.retry_index,
                        **browser_state.runtime_event_context.browser_dimension_fields(),
                    )
                    raise blank_page_error or e

        if scraped_page is None:
            raise EmptyScrapePage()

        extract_action_prompt = ""
        use_caching = False

        if persist_artifacts:
            await self._persist_scrape_artifacts(
                task=task,
                step=step,
                scraped_page=scraped_page,
                context=context,
            )
        LOG.info(
            "Scraped website",
            sampling=True,
            step_order=step.order,
            step_retry=step.retry_index,
            num_elements=len(scraped_page.elements),
            url=task.url,
        )
        extract_action_prompt = ""
        prompt_name = EXTRACT_ACTION_PROMPT_NAME  # Default; overwritten below for non-CUA engines
        without_page_information = False
        if engine not in CUA_ENGINES:
            build_result = await self._build_extract_action_prompt(
                task,
                step,
                browser_state,
                scraped_page,
                verification_code_check=bool(task.totp_verification_url or task.totp_identifier),
                expire_verification_code=True,
            )
            extract_action_prompt = build_result.prompt
            use_caching = build_result.use_caching
            prompt_name = build_result.prompt_name
            without_page_information = build_result.without_page_information

        _scrape_span.set_attribute("element_count", len(scraped_page.elements))
        _scrape_span.set_attribute("prompt_name", prompt_name)
        _scrape_span.set_attribute("use_caching", bool(use_caching))
        return StepPromptResult(
            scraped_page=scraped_page,
            extract_action_prompt=extract_action_prompt,
            use_caching=use_caching,
            prompt_name=prompt_name,
            without_page_information=without_page_information,
        )

    @traced(name="skyvern.agent.persist_artifacts")
    async def _persist_scrape_artifacts(
        self,
        *,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        context: SkyvernContext | None,
    ) -> None:
        """
        Persist the core scrape artifacts (HTML + element metadata) for a step.
        This is used both for regular runs and when adopting a speculative plan.
        """
        _artifacts_span = otel_trace.get_current_span()
        _artifacts_span.set_attribute("artifact_archive_enabled", bool(context))
        _artifacts_span.set_attribute("element_count", len(scraped_page.elements))
        _artifacts_span.set_attribute("html_bytes", len(scraped_page.html) if scraped_page.html else 0)

        # Called only for its last_used_element_tree side effect, which later readers depend on. The stored copies
        # are redacted; the live trees still feed the prompt and origin binding.
        scraped_page.build_element_tree(ElementTreeFormat.HTML)
        stored_element_tree, stored_element_tree_trimmed = redact_input_values_in_element_trees(
            scraped_page.element_tree
        )
        element_tree_in_prompt = "".join(json_to_html(element) for element in stored_element_tree_trimmed)

        if context:
            attempt = context.multi_field_totp.get(task.task_id)
            if attempt and attempt.code_source == "external":
                context.register_secret_value(context.totp_codes.get(f"{task.task_id}_totp_cache"))
            app.ARTIFACT_MANAGER.accumulate_scrape_to_archive(
                step=step,
                html=scraped_page.html.encode("utf-8"),
                id_css_map=json.dumps(scraped_page.id_to_css_dict, indent=2).encode("utf-8"),
                id_frame_map=json.dumps(scraped_page.id_to_frame_dict, indent=2).encode("utf-8"),
                element_tree=json.dumps(stored_element_tree, indent=2).encode("utf-8"),
                element_tree_trimmed=json.dumps(stored_element_tree_trimmed, indent=2).encode("utf-8"),
                element_tree_in_prompt=element_tree_in_prompt.encode("utf-8"),
            )
        else:
            scrape_artifact_types = [
                ArtifactType.HTML_SCRAPE,
                ArtifactType.VISIBLE_ELEMENTS_ID_CSS_MAP,
                ArtifactType.VISIBLE_ELEMENTS_ID_FRAME_MAP,
                ArtifactType.VISIBLE_ELEMENTS_TREE,
                ArtifactType.VISIBLE_ELEMENTS_TREE_TRIMMED,
                ArtifactType.VISIBLE_ELEMENTS_TREE_IN_PROMPT,
            ]
            results = await asyncio.gather(
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step, artifact_type=ArtifactType.HTML_SCRAPE, data=scraped_page.html.encode("utf-8")
                ),
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step,
                    artifact_type=ArtifactType.VISIBLE_ELEMENTS_ID_CSS_MAP,
                    data=json.dumps(scraped_page.id_to_css_dict, indent=2).encode("utf-8"),
                ),
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step,
                    artifact_type=ArtifactType.VISIBLE_ELEMENTS_ID_FRAME_MAP,
                    data=json.dumps(scraped_page.id_to_frame_dict, indent=2).encode("utf-8"),
                ),
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step,
                    artifact_type=ArtifactType.VISIBLE_ELEMENTS_TREE,
                    data=json.dumps(stored_element_tree, indent=2).encode("utf-8"),
                ),
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step,
                    artifact_type=ArtifactType.VISIBLE_ELEMENTS_TREE_TRIMMED,
                    data=json.dumps(stored_element_tree_trimmed, indent=2).encode("utf-8"),
                ),
                app.ARTIFACT_MANAGER.create_artifact(
                    step=step,
                    artifact_type=ArtifactType.VISIBLE_ELEMENTS_TREE_IN_PROMPT,
                    data=element_tree_in_prompt.encode("utf-8"),
                ),
                return_exceptions=True,
            )
            failures = [
                (artifact_type, result)
                for artifact_type, result in zip(scrape_artifact_types, results, strict=True)
                if isinstance(result, BaseException)
            ]
            for artifact_type, exc in failures:
                LOG.error(
                    "Failed to persist scrape artifact",
                    artifact_type=artifact_type,
                    step_id=step.step_id,
                    task_id=task.task_id,
                    step_order=step.order,
                    step_retry=step.retry_index,
                    error=str(exc),
                )
            if failures:
                raise failures[0][1]

        try:
            await app.AGENT_FUNCTION.on_step_scrape_persisted(task, step, scraped_page)
        except Exception as error:
            LOG.warning("Step scrape hook failed", step_id=step.step_id, error_type=type(error).__name__)

    @staticmethod
    def _build_extract_action_cache_variant(
        verification_code_check: bool,
        show_close_page_action: bool,
        complete_criterion: str | None,
        show_new_tab_action: bool = False,
        show_switch_tab_action: bool = False,
        enriched_tree_enabled: bool = False,
        llm_screenshots_enabled: bool = True,
        slim_output: str | None = None,
        has_data_extraction_goal: bool = False,
        enable_new_planner_actions: bool = False,
        planner_mini_goal_improvements: bool = False,
        extra_action_guidance: str | None = None,
    ) -> str:
        """
        Build a short-but-unique cache variant identifier so extract-action prompts that
        differ meaningfully (OTP, close-page availability, complete-criterion presence, slim output,
        data extraction goal availability, new planner actions) do not reuse the same Vertex cache object.
        """
        variant_parts: list[str] = []
        if verification_code_check:
            variant_parts.append("vc")
        if extra_action_guidance:
            digest = hashlib.sha256(extra_action_guidance.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
            variant_parts.append(f"g{digest}")
        if show_close_page_action:
            variant_parts.append("cp")
        if show_new_tab_action:
            variant_parts.append("nt")
        if show_switch_tab_action:
            variant_parts.append("st")
        if has_data_extraction_goal:
            variant_parts.append("de")
        if enable_new_planner_actions:
            variant_parts.append("np")
        if planner_mini_goal_improvements:
            variant_parts.append("oi")
        if enriched_tree_enabled:
            variant_parts.append("et")
        if enriched_tree_enabled and not llm_screenshots_enabled:
            variant_parts.append("ni")
        if complete_criterion:
            variant_parts.append("cc")
        if slim_output:
            variant_parts.append(f"slim_{slim_output}")
        return "-".join(variant_parts) if variant_parts else "std"

    async def _create_vertex_cache_for_task(
        self,
        task: Task,
        static_prompt: str,
        context: SkyvernContext,
        llm_key_override: str | None,
        prompt_variant: str | None = None,
    ) -> None:
        """
        Create a Vertex AI cache for the task's static prompt.

        Uses llm_key as cache key to enable cache sharing across tasks with the same model.

        Args:
            task: The task to create cache for
            static_prompt: The static prompt content to cache
            context: The Skyvern context to store the cache name in
            llm_key_override: Optional override when we explicitly pick an LLM key
            prompt_variant: Cache variant identifier (std/vc/ml/etc.)
        """
        if run_us_only_llm_key():
            return
        resolved_llm_key = llm_key_override or task.llm_key

        if not resolved_llm_key:
            LOG.warning(
                "Cannot create Vertex AI cache without llm_key, skipping cache creation",
                task_id=task.task_id,
            )
            return

        cache_variant = prompt_variant or "std"

        try:
            LOG.debug(
                "Attempting Vertex AI cache creation",
                task_id=task.task_id,
                llm_key=resolved_llm_key,
                cache_variant=cache_variant,
            )
            cache_manager = get_cache_manager()

            variant_suffix = f"-{cache_variant}" if cache_variant else ""

            cache_key = f"{EXTRACT_ACTION_CACHE_KEY_PREFIX}{variant_suffix}-{resolved_llm_key}"

            # Get the actual model name from LLM config to ensure correct format
            # (e.g., "gemini-3.1-flash-lite" with decimal, not "gemini-3-1-flash-lite")
            model_name = "gemini-3-flash-preview"  # Default

            try:
                llm_config = LLMConfigRegistry.get_config(resolved_llm_key)
                extracted_name = None

                # For router configs (LLMRouterConfig), extract from model_list primary model FIRST
                # This must be checked before model_name since router model_name is just an identifier
                # (e.g., "gemini-3.0-flash-gpt-5-mini-fallback-router"), not an actual Vertex model
                if hasattr(llm_config, "model_list") and hasattr(llm_config, "main_model_group"):
                    # Find the primary model in model_list by matching main_model_group
                    for model_entry in llm_config.model_list:
                        if model_entry.model_name == llm_config.main_model_group:
                            # Extract actual model name from litellm_params
                            model_param = model_entry.litellm_params.get("model", "")
                            if "vertex_ai/" in model_param:
                                extracted_name = model_param.split("/")[-1]
                            elif model_param.startswith("gemini-"):
                                extracted_name = model_param
                            break

                # Try to extract from model_name if it contains "vertex_ai/" or starts with "gemini-"
                if not extracted_name and hasattr(llm_config, "model_name") and isinstance(llm_config.model_name, str):
                    if "vertex_ai/" in llm_config.model_name:
                        # Direct Vertex config: "vertex_ai/gemini-3-flash-preview" -> "gemini-3-flash-preview"
                        extracted_name = llm_config.model_name.split("/")[-1]
                    elif llm_config.model_name.startswith("gemini-"):
                        # Already in correct format
                        extracted_name = llm_config.model_name

                # For router/fallback configs, extract from api_base or infer from key name
                if not extracted_name and hasattr(llm_config, "litellm_params") and llm_config.litellm_params:
                    params = llm_config.litellm_params
                    api_base = getattr(params, "api_base", None)
                    if api_base and isinstance(api_base, str) and "/models/" in api_base:
                        # Extract from URL: .../models/gemini-3-flash-preview -> "gemini-3-flash-preview"
                        extracted_name = api_base.split("/models/")[-1]

                # For router configs without api_base, infer from the llm_key itself
                if not extracted_name:
                    # Extract version from llm_key (e.g., VERTEX_GEMINI_1_5_FLASH -> "1_5" or VERTEX_GEMINI_3.0_FLASH -> "3.0")
                    # Pattern: GEMINI_{version}_{flavor} where version can use dots, underscores, or dashes
                    version_match = re.search(r"GEMINI[_-](\d+[._-]\d+)", resolved_llm_key, re.IGNORECASE)
                    version = version_match.group(1).replace("_", ".").replace("-", ".") if version_match else "3"

                    # Determine flavor
                    if "_PRO_" in resolved_llm_key or resolved_llm_key.endswith("_PRO"):
                        extracted_name = f"gemini-{version}-pro"
                    elif "_FLASH_LITE_" in resolved_llm_key or resolved_llm_key.endswith("_FLASH_LITE"):
                        extracted_name = f"gemini-{version}-flash-lite"
                    else:
                        # Default to flash flavor
                        extracted_name = f"gemini-{version}-flash"

                if extracted_name:
                    model_name = extracted_name
            except Exception as e:
                LOG.debug("Failed to extract model name from config, using default", error=str(e))

            # Normalize model name to the canonical Vertex identifier (e.g., gemini-3-flash-preview).
            # Preserve preview suffixes so we don't strip required identifiers (e.g., gemini-3-flash-preview).
            match = re.search(
                r"(gemini-\d+(?:\.\d+)?-(?:flash-lite|flash|pro)(?:-preview)?)", model_name, re.IGNORECASE
            )
            if match:
                model_name = match.group(1).lower()

            # Create cache for this task
            # Use asyncio.to_thread to offload blocking HTTP request (requests.post)
            # This prevents freezing the event loop during cache creation
            cache_data = await asyncio.to_thread(
                cache_manager.create_cache,
                model_name=model_name,
                static_content=static_prompt,
                cache_key=cache_key,
                ttl_seconds=3600,  # 1 hour
            )

            # Store cache metadata in context
            context.vertex_cache_name = cache_data["name"]
            context.vertex_cache_key = cache_key
            context.vertex_cache_variant = cache_variant

            LOG.debug(
                "Created Vertex AI cache for task",
                task_id=task.task_id,
                cache_key=cache_key,
                cache_name=cache_data["name"],
                model_name=model_name,
                cache_variant=cache_variant,
            )
        except Exception as e:
            LOG.warning(
                "Failed to create Vertex AI cache, proceeding without caching",
                task_id=task.task_id,
                error=str(e),
                exc_info=True,
            )

    @traced(name="skyvern.agent.prompt_build")
    async def _build_extract_action_prompt(
        self,
        task: Task,
        step: Step,
        browser_state: BrowserState,
        scraped_page: ScrapedPage,
        verification_code_check: bool = False,
        expire_verification_code: bool = False,
    ) -> PromptBuildResult:
        actions_and_results_str = await self._get_action_results(task)

        # Generate the extract action prompt
        context = skyvern_context.ensure_context()
        complete_criterion_is_untrusted = bool(task.complete_criterion and context.complete_criterion_is_untrusted)
        starting_url = task.url
        page = await browser_state.get_working_page()
        current_url = await read_current_url(page) if page else starting_url
        final_navigation_payload = self._build_navigation_payload(
            task, expire_verification_code=expire_verification_code, step=step, scraped_page=scraped_page
        )
        prompt_kwargs = _replace_multi_field_totp_prompt_code(
            task.task_id,
            {
                "navigation_goal": task.navigation_goal,
                "data_extraction_goal": task.data_extraction_goal,
                "navigation_payload_str": json.dumps(final_navigation_payload),
                "error_code_mapping_str": json.dumps(task.error_code_mapping) if task.error_code_mapping else None,
                "complete_criterion": task.complete_criterion.strip() if task.complete_criterion else None,
                "terminate_criterion": task.terminate_criterion.strip() if task.terminate_criterion else None,
            },
        )

        task_type = task.task_type if task.task_type else TaskType.general
        template = ""
        without_page_information = False
        if task_type == TaskType.general:
            template = EXTRACT_ACTION_TEMPLATE
        elif task_type == TaskType.validation:
            template = DECISIVE_CRITERION_VALIDATE_TEMPLATE
        elif task_type == TaskType.action:
            # Inference uses only the caller's goal. An exception retains this phase on the in-flight step.
            step._inferring_action_instruction = True
            prompt = prompt_engine.load_prompt(
                "infer-action-type", navigation_goal=prompt_kwargs["navigation_goal"], prompt_name="infer-action-type"
            )
            llm_api_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(
                task.llm_key, default=get_org_aware_primary_llm_api_handler()
            )
            json_response = await llm_api_handler(
                prompt=prompt, step=step, prompt_name="infer-action-type", system_prompt=task.workflow_system_prompt
            )
            if json_response.get("error"):
                raise FailedToParseActionInstruction(
                    reason=json_response.get("thought"), error_type=json_response.get("error")
                )

            inferred_actions: list[dict[str, Any]] = json_response.get("inferred_actions", [])
            if not inferred_actions:
                raise FailedToParseActionInstruction(reason=json_response.get("thought"), error_type="EMPTY_ACTION")

            action_type: str = inferred_actions[0].get("action_type") or ""
            action_type = ActionType[action_type.upper()]

            if action_type == ActionType.CLICK:
                template = "single-click-action"
            elif action_type == ActionType.INPUT_TEXT:
                template = "single-input-action"
            elif action_type == ActionType.UPLOAD_FILE:
                template = "single-upload-action"
            elif action_type == ActionType.SELECT_OPTION:
                template = "single-select-action"
            elif action_type == ActionType.HOVER:
                template = "single-hover-action"
            else:
                raise UnsupportedActionType(action_type=action_type)
            step._inferring_action_instruction = False

        if not template:
            raise UnsupportedTaskType(task_type=task_type)

        # Validation evidence router (SKY-10620 Route B)
        local_datetime = datetime.now(context.tz_info).isoformat()
        if task_type == TaskType.validation:
            router_result = await resolve_validation_evidence_route(
                task=task,
                step=step,
                complete_criterion=prompt_kwargs["complete_criterion"],
                terminate_criterion=prompt_kwargs["terminate_criterion"],
                navigation_payload_str=prompt_kwargs["navigation_payload_str"],
                error_code_mapping_str=prompt_kwargs["error_code_mapping_str"],
                local_datetime=local_datetime,
            )
            without_page_information = (
                router_result.effective_without_page_information or context.validation_without_page_information
            )

            _prompt_build_span = otel_trace.get_current_span()
            _prompt_build_span.set_attribute("validation.router.mode", str(router_result.mode))
            _prompt_build_span.set_attribute("validation.router.decision", str(router_result.decision))
            if router_result.evidence_kind is not None:
                _prompt_build_span.set_attribute("validation.router.evidence_kind", str(router_result.evidence_kind))
            if router_result.confidence is not None:
                _prompt_build_span.set_attribute("validation.router.confidence", float(router_result.confidence))
            if router_result.failure_reason is not None:
                _prompt_build_span.set_attribute("validation.router.failure_reason", str(router_result.failure_reason))
            _prompt_build_span.set_attribute("validation.without_page_information", bool(without_page_information))

            LOG.info(
                "Validation evidence router decision",
                task_id=task.task_id,
                mode=str(router_result.mode),
                decision=str(router_result.decision),
                evidence_kind=str(router_result.evidence_kind) if router_result.evidence_kind else None,
                confidence=router_result.confidence,
                failure_code=str(router_result.failure_reason) if router_result.failure_reason else None,
                without_page_information=without_page_information,
            )

        slim_output = await get_slim_output_template_value(template)

        # Reset cached prompt and cache reference by default; we will set them below if caching is enabled.
        # This prevents extract-action cache from being attached to other prompts (e.g. validation).
        context.cached_static_prompt = None
        context.cached_task_prompt = None
        context.vertex_cache_name = None

        # Check if prompt caching is enabled for extract-action
        use_caching = False
        prompt_caching_settings = await self._get_prompt_caching_settings(context)
        handler_for_key = LLMAPIHandlerFactory.get_override_llm_api_handler(
            task.llm_key, default=get_org_aware_primary_llm_api_handler()
        )
        # A bound LLMCaller.call exposes no llm_key and never adds a cache mark, so it stays off.
        handler_llm_key = getattr(handler_for_key, "llm_key", None)
        effective_llm_key = task.llm_key or handler_llm_key
        handler_marks_cached_prompt = False
        if isinstance(handler_llm_key, str) and LLMConfigRegistry.is_registered(handler_llm_key):
            handler_config = LLMConfigRegistry.get_config(handler_llm_key)
            handler_marks_cached_prompt = uses_only_anthropic_models(handler_config) or takes_openai_cache_marks(
                handler_config
            )
        cache_enabled = (
            prompt_caching_settings.get(EXTRACT_ACTION_PROMPT_NAME)
            or prompt_caching_settings.get(EXTRACT_ACTION_TEMPLATE)
            or (template == EXTRACT_ACTION_TEMPLATE and handler_marks_cached_prompt)
        )
        LOG.debug(
            "Extract-action prompt caching evaluation",
            template=template,
            cache_enabled=cache_enabled,
            prompt_caching_settings=prompt_caching_settings,
            task_llm_key=task.llm_key,
            effective_llm_key=effective_llm_key,
        )
        element_tree_format = ElementTreeFormat.HTML
        # SKY-9718 Layer 1: extract-action is a planner template — keep Skyvern
        # internal IDs (default `html_need_skyvern_attrs=True`) and apply the
        # 3 lean transforms.
        use_lean_tree = context.enable_lean_element_tree
        if use_lean_tree:
            elements_for_prompt = scraped_page.build_lean_elements_tree(
                element_tree_format,
                # compress_long_href stays OFF — the planner reads the href
                # to decide whether to click a link (destination signal).
                compress_long_href=False,
                compress_image_src=True,
                strip_url_query_strings=True,
                # non-navigable hrefs (javascript:/empty/'#') carry no
                # destination signal, so they're safe to drop for the planner.
                compress_nonnavigable_href=True,
            )
        else:
            elements_for_prompt = scraped_page.build_element_tree(element_tree_format)

        open_tabs_context = await build_open_tabs_context(browser_state, page)
        show_close_page_action = open_tabs_context is not None
        # NEW_TAB/SWITCH_TAB are gated behind a flag (default off) so single-tab tasks are
        # unaffected. SWITCH_TAB additionally requires >= 2 open tabs, like CLOSE_PAGE.
        multi_tab_enabled = await self._is_multi_tab_control_enabled(context)
        show_new_tab_action = multi_tab_enabled
        show_switch_tab_action = multi_tab_enabled and open_tabs_context is not None
        llm_screenshots_enabled = context.llm_screenshots_enabled_for_prompt(retry_index=step.retry_index)
        enriched_tree_enabled = context.enriched_tree_enabled()

        # Off keeps pre-PR behavior: the planner is never offered these actions, so the parser and
        # is_goal_achieved branches stay dormant. Per-run randomization, like DISABLE_USER_GOAL_CHECK.
        enable_new_planner_actions = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
            "ENABLE_NEW_PLANNER_ACTIONS",
            task.workflow_run_id if task.workflow_run_id else task.task_id,
            properties={"task_url": task.url, "organization_id": task.organization_id},
        )
        extra_action_guidance = await app.AGENT_FUNCTION.get_extra_extract_action_guidance(task)
        if submission_evidence := await app.AGENT_FUNCTION.page_submission_evidence(task=task):
            extra_action_guidance = f"{extra_action_guidance or ''}\n{submission_evidence}"

        # SKY-9983: render per-step-changing sections (action history, dialogs, tabs) after the
        # element tree so provider prefix caches can hit the tree across steps on the same page.
        stable_prefix_ordering = False
        if template == EXTRACT_ACTION_TEMPLATE:
            stable_prefix_ordering = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "EXTRACT_ACTION_STABLE_PREFIX",
                task.workflow_run_id if task.workflow_run_id else task.task_id,
                properties={"task_url": task.url, "organization_id": task.organization_id},
            )

        # Offer PASTE_TEXT (fill a spreadsheet grid with one tab/newline block) only under the umbrella,
        # so grid-fill guidance is scoped to the eval org until proven out.
        planner_mini_goal_improvements = settings.PLANNER_MINI_GOAL_IMPROVEMENTS
        if not planner_mini_goal_improvements:
            try:
                planner_mini_goal_improvements = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                    "PLANNER_MINI_GOAL_IMPROVEMENTS",
                    task.organization_id,
                    properties={"organization_id": task.organization_id},
                )
            except Exception:
                LOG.warning(
                    "Failed to resolve PLANNER_MINI_GOAL_IMPROVEMENTS feature flag; using settings default",
                    organization_id=task.organization_id,
                    exc_info=True,
                )
                planner_mini_goal_improvements = settings.PLANNER_MINI_GOAL_IMPROVEMENTS

        # Format-then-clear so a render failure can't drop the signal permanently;
        # gate on extract-action template since other task types don't render it.
        recent_dialog_messages_str = (
            context.format_recent_dialog_messages() if template == EXTRACT_ACTION_TEMPLATE else None
        )

        # Keep both render paths on the same substituted kwargs, including fields added later.
        prompt_kwargs = _replace_multi_field_totp_prompt_code(
            task.task_id,
            {
                **prompt_kwargs,
                "starting_url": starting_url,
                "current_url": current_url,
                "enable_new_planner_actions": enable_new_planner_actions,
                "planner_mini_goal_improvements": planner_mini_goal_improvements,
                "action_history": actions_and_results_str,
                "local_datetime": local_datetime,
                "verification_code_check": verification_code_check,
                "extra_action_guidance": extra_action_guidance,
                "complete_criterion_is_untrusted": complete_criterion_is_untrusted,
                "show_close_page_action": show_close_page_action,
                "show_new_tab_action": show_new_tab_action,
                "show_switch_tab_action": show_switch_tab_action,
                "open_tabs_context": open_tabs_context,
                "recent_dialog_messages_str": recent_dialog_messages_str,
                "llm_screenshots_enabled": llm_screenshots_enabled,
                "enriched_tree_enabled": enriched_tree_enabled,
                "slim_output": slim_output,
                "stable_prefix_ordering": stable_prefix_ordering,
            },
        )

        if template == DECISIVE_CRITERION_VALIDATE_TEMPLATE and cache_enabled:
            LOG.warning("Prompt caching is not supported for validation prompts; using uncached render")
            cache_enabled = False

        if template == EXTRACT_ACTION_TEMPLATE and cache_enabled:
            try:
                # Try to load split templates for caching
                cache_variant = self._build_extract_action_cache_variant(
                    verification_code_check=verification_code_check,
                    extra_action_guidance=prompt_kwargs["extra_action_guidance"],
                    show_close_page_action=show_close_page_action,
                    show_new_tab_action=show_new_tab_action,
                    show_switch_tab_action=show_switch_tab_action,
                    complete_criterion=prompt_kwargs["complete_criterion"],
                    enriched_tree_enabled=enriched_tree_enabled,
                    llm_screenshots_enabled=llm_screenshots_enabled,
                    slim_output=slim_output,
                    has_data_extraction_goal=bool(prompt_kwargs["data_extraction_goal"]),
                    enable_new_planner_actions=enable_new_planner_actions,
                    planner_mini_goal_improvements=planner_mini_goal_improvements,
                )
                static_prompt = prompt_engine.load_prompt(f"{template}-static", **prompt_kwargs)
                dynamic_prompt = prompt_engine.load_prompt(
                    f"{template}-dynamic",
                    elements=elements_for_prompt,
                    **prompt_kwargs,
                )
                secret_values = app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(task.workflow_run_id)
                if settings.ENABLE_SECRET_ARTIFACT_REDACTION and secret_values:
                    static_prompt = redact_secrets_from_text(
                        static_prompt,
                        secret_values,
                        placeholder_ids=app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(
                            task.workflow_run_id
                        ),
                        match_after_escapes=True,
                    )

                # Store static prompt for caching and continue sending it alongside the dynamic section.
                # Vertex explicit caching expects the static content to still be present in the request so the
                # first call succeeds even if the cache is cold. The cached reference simply lets the service
                # reuse the static portion internally.
                context.cached_static_prompt = static_prompt
                task_prompt, page_data_marker, _ = dynamic_prompt.lstrip().partition(UNTRUSTED_WEB_PAGE_DATA_BEGIN)
                # Not redacted here: the LLM handler redacts it with the prompt's secret set, so it stays a prefix
                # of the text sent (the run's full set here also covers runtime OTPs the prompt keeps).
                context.cached_task_prompt = task_prompt if page_data_marker and task_prompt else None
                context.use_prompt_caching = True
                use_caching = True

                # Gemini 4 supports only implicit caching.
                if effective_llm_key and "GEMINI" in effective_llm_key and "GEMINI_4_" not in effective_llm_key:
                    await self._create_vertex_cache_for_task(
                        task,
                        static_prompt,
                        context,
                        effective_llm_key,
                        prompt_variant=cache_variant,
                    )

                combined_prompt = f"{static_prompt.rstrip()}\n\n{dynamic_prompt.lstrip()}"

                combined_token_count = count_tokens(combined_prompt)

                # SKY-9718: stash the breakdown on the cached split-template path too —
                # load_prompt_with_elements_tracked never sees this prompt, so the
                # downstream LLM API handler would otherwise log nothing for it.
                context.last_prompt_breakdown = {
                    "total_tokens_local": combined_token_count,
                    "template_name": f"{template}-cached",
                }

                if combined_token_count > DEFAULT_MAX_TOKENS:
                    # The cached split-template path renders static+dynamic separately,
                    # so the load_prompt_with_elements ceiling logic never sees this
                    # prompt. Raise the dedicated sentinel to trigger the except below,
                    # which falls through to the full load_prompt_with_elements render
                    # where the fallback drop chain can apply.
                    raise _PromptCeilingExceeded(f"cached extract-action prompt exceeded {DEFAULT_MAX_TOKENS} tokens")

                LOG.info(
                    "Using cached prompt",
                    sampling=True,
                    task_id=task.task_id,
                    prompt_name=EXTRACT_ACTION_PROMPT_NAME,
                    cache_variant=cache_variant,
                    stable_prefix_ordering=stable_prefix_ordering,
                )
                # Map template to prompt_name for logging/caching guards
                prompt_name = EXTRACT_ACTION_PROMPT_NAME if template == EXTRACT_ACTION_TEMPLATE else template
                _prompt_build_span = otel_trace.get_current_span()
                _prompt_build_span.set_attribute("prompt_name", prompt_name)
                _prompt_build_span.set_attribute("prompt_tokens", combined_token_count)
                _prompt_build_span.set_attribute("use_caching", bool(use_caching))
                _prompt_build_span.set_attribute("stable_prefix_ordering", stable_prefix_ordering)
                if recent_dialog_messages_str is not None:
                    context.clear_recent_dialog_messages()
                return PromptBuildResult(
                    prompt=combined_prompt,
                    use_caching=use_caching,
                    prompt_name=prompt_name,
                    without_page_information=False,
                )

            except Exception as e:
                LOG.warning("Failed to load cached prompt templates, falling back to original", error=str(e))
                # Fall through to original behavior

        # Original behavior - load full prompt
        if template == DECISIVE_CRITERION_VALIDATE_TEMPLATE and without_page_information:
            full_prompt = prompt_engine.load_prompt(
                template,
                navigation_goal=prompt_kwargs["navigation_goal"],
                navigation_payload_str=prompt_kwargs["navigation_payload_str"],
                data_extraction_goal=prompt_kwargs["data_extraction_goal"],
                error_code_mapping_str=prompt_kwargs["error_code_mapping_str"],
                local_datetime=local_datetime,
                complete_criterion=prompt_kwargs["complete_criterion"],
                terminate_criterion=prompt_kwargs["terminate_criterion"],
                without_page_information=True,
                prompt_name=template,
            )
        else:
            full_prompt = load_prompt_with_elements(
                element_tree_builder=scraped_page,
                prompt_engine=prompt_engine,
                template_name=template,
                **prompt_kwargs,
                lean_compress_long_href=False,
                lean_compress_image_src=context.enable_lean_element_tree,
                lean_strip_url_query_strings=context.enable_lean_element_tree,
                lean_compress_nonnavigable_href=context.enable_lean_element_tree,
            )

        # Map template to prompt_name for logging/caching guards
        prompt_name = EXTRACT_ACTION_PROMPT_NAME if template == EXTRACT_ACTION_TEMPLATE else template

        # Tag the span so we can explain the 26x p95/p50 variance — prompt size
        # is almost always the reason prompt_build gets slow.
        _prompt_build_span = otel_trace.get_current_span()
        _prompt_build_span.set_attribute("prompt_name", prompt_name)
        _prompt_build_span.set_attribute("prompt_tokens", count_tokens(full_prompt))
        _prompt_build_span.set_attribute("use_caching", bool(use_caching))
        _prompt_build_span.set_attribute("stable_prefix_ordering", stable_prefix_ordering)

        if recent_dialog_messages_str is not None:
            context.clear_recent_dialog_messages()

        return PromptBuildResult(
            prompt=full_prompt,
            use_caching=use_caching,
            prompt_name=prompt_name,
            without_page_information=without_page_information,
        )

    async def _get_prompt_caching_settings(self, context: SkyvernContext) -> dict[str, bool]:
        """
        Resolve prompt caching settings for the current run.

        We prefer explicit overrides via LLMAPIHandlerFactory.set_prompt_caching_settings(), which
        are mostly used by scripts/tests. When no override exists, evaluate the PostHog experiment
        once per context and cache the result on the context to avoid repeated lookups.
        """
        explicit_settings = LLMAPIHandlerFactory.prompt_caching_settings()
        if explicit_settings is not None:
            return explicit_settings

        if context.prompt_caching_settings is not None:
            return context.prompt_caching_settings

        distinct_id = context.run_id or context.workflow_run_id or context.task_id
        organization_id = context.organization_id
        context.prompt_caching_settings = {}

        if not distinct_id or not organization_id:
            return context.prompt_caching_settings

        try:
            enabled = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "PROMPT_CACHING_OPTIMIZATION",
                distinct_id,
                properties={"organization_id": organization_id},
            )
        except Exception as exc:
            LOG.warning(
                "Failed to evaluate prompt caching experiment; defaulting to disabled",
                distinct_id=distinct_id,
                organization_id=organization_id,
                error=str(exc),
            )
            return context.prompt_caching_settings

        if enabled:
            context.prompt_caching_settings = {
                EXTRACT_ACTION_PROMPT_NAME: True,
                EXTRACT_ACTION_TEMPLATE: True,
            }
            LOG.info(
                "Prompt caching optimization enabled",
                distinct_id=distinct_id,
                organization_id=organization_id,
            )

        return context.prompt_caching_settings

    async def _is_multi_tab_control_enabled(self, context: SkyvernContext) -> bool:
        distinct_id = context.run_id or context.workflow_run_id or context.task_id
        organization_id = context.organization_id
        if not distinct_id or not organization_id:
            return False
        try:
            return await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "MULTI_TAB_CONTROL",
                distinct_id,
                properties={"organization_id": organization_id},
            )
        except Exception as exc:
            LOG.warning(
                "Failed to evaluate multi-tab control experiment; defaulting to disabled",
                distinct_id=distinct_id,
                organization_id=organization_id,
                error=str(exc),
            )
            return False

    def _build_navigation_payload(
        self,
        task: Task,
        expire_verification_code: bool = False,
        step: Step | None = None,
        scraped_page: ScrapedPage | None = None,
    ) -> dict[str, Any] | list | str | None:
        final_navigation_payload = deepcopy(task.navigation_payload)
        credential_references: set[str] = set()
        if (
            task.workflow_run_id is not None
            and task.workflow_run_id in app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts
        ):
            workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(task.workflow_run_id)
            final_navigation_payload = workflow_run_context.represent_plaintext_secrets_as_placeholders(
                final_navigation_payload
            )
            for entry in _multi_field_totp_credential_entries(final_navigation_payload):
                reference = entry.get("totp")
                if isinstance(reference, str) and workflow_run_context.get_original_secret_value_or_none(
                    workflow_run_context.totp_secret_value_key(reference)
                ):
                    credential_references.add(reference)

        current_context = skyvern_context.ensure_context()
        attempt = current_context.multi_field_totp.get(task.task_id)
        rejection = current_context.multi_field_totp_rejections.get(task.task_id)
        rejected_inline_code = None
        unsupported_inline_code = None
        external_candidate_digits = None

        def admit_external_code(value: str | None) -> str | None:
            nonlocal unsupported_inline_code, external_candidate_digits
            if value is None or value in credential_references:
                return None
            digits = len(skyvern_context.strip_multi_field_totp_code_separators(value))
            has_box_inputs = scraped_page is not None and multi_field_totp_candidate_input_count(scraped_page) >= 2
            if attempt is not None or rejection is not None or has_box_inputs:
                skyvern_context.register_multi_field_totp_candidate(value, task_id=task.task_id, for_multi_field=True)
            group = _multi_field_totp_box_group(scraped_page, digits) if step is not None else None
            if rejection is not None:
                digits = rejection.expected_digits
            elif group is not None:
                digits = len(group)
            elif attempt is not None:
                digits = attempt.expected_digits
            if attempt is not None or rejection is not None or group is not None:
                external_candidate_digits = digits
                normalized = normalize_multi_field_totp_code(value, digits, task_id=task.task_id)
                if normalized is None:
                    unsupported_inline_code = value
                    if current_context.totp_codes.get(task.task_id) == value:
                        current_context.pop_totp_code(task.task_id)
                return normalized
            if has_box_inputs and not skyvern_context.is_supported_multi_field_totp_code(value):
                return normalize_multi_field_totp_code(value, task_id=task.task_id)
            return value

        verification_code = current_context.totp_codes.get(task.task_id)
        transient_from_seed = verification_code in current_context.seed_generated_totp_values.get(task.task_id, set())
        verification_code = admit_external_code(verification_code)
        if (
            verification_code
            and rejection
            and hashlib.sha256(verification_code.encode()).hexdigest() == rejection.rejected_code_hash
        ):
            rejected_inline_code = verification_code
            verification_code = None
            current_context.pop_totp_code(task.task_id)
        external_code = verification_code if attempt is None or verification_code != attempt.hint_code else None
        payload_candidates = list(iter_totp_from_navigation_inputs(final_navigation_payload))
        for candidate in payload_candidates[1:]:
            if candidate.get_otp_type() == OTPType.TOTP:
                admit_external_code(candidate.value)
        payload_otp = payload_candidates[0] if payload_candidates else None
        if (
            payload_otp
            and payload_otp.get_otp_type() == OTPType.TOTP
            and (attempt is None or payload_otp.value != attempt.hint_code)
        ):
            payload_code = admit_external_code(payload_otp.value)
            if (
                payload_code
                and rejection
                and hashlib.sha256(payload_code.encode()).hexdigest() == rejection.rejected_code_hash
            ):
                rejected_inline_code = payload_otp.value
            elif payload_code:
                external_code = payload_code
                transient_from_seed = False

        if step and scraped_page is not None:
            totp_secret: str | None = None
            candidates: dict[str, str] = {}
            if (
                isinstance(final_navigation_payload, (dict, list))
                and task.workflow_run_id in app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts
            ):
                workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(task.workflow_run_id)
                active_key = current_context.active_credential_parameter_key
                active_value = workflow_run_context.values.get(active_key) if active_key else None
                active_placeholder = active_value.get("totp") if isinstance(active_value, dict) else None
                for value in _multi_field_totp_credential_entries(final_navigation_payload):
                    totp_placeholder = value.get("totp")
                    if not isinstance(totp_placeholder, str) or not totp_placeholder:
                        continue
                    secret_key = workflow_run_context.totp_secret_value_key(totp_placeholder)
                    candidate_secret = workflow_run_context.get_original_secret_value_or_none(secret_key)
                    if candidate_secret:
                        candidates[totp_placeholder] = candidate_secret
                if active_key and isinstance(active_placeholder, str):
                    totp_secret = candidates.get(active_placeholder)
                if totp_secret is None and len(candidates) == 1:
                    totp_secret = next(iter(candidates.values()))
                if candidates and totp_secret is None:
                    LOG.info("No unambiguous active credential for multi-field TOTP", task_id=task.task_id)
                    current_context.totp_codes.pop(f"{task.task_id}_secret", None)
                    if attempt is not None and attempt.code_source == "secret":
                        if verification_code == attempt.hint_code:
                            current_context.pop_totp_code(task.task_id)
                            verification_code = None
                        current_context.multi_field_totp.pop(task.task_id)
                        current_context.totp_codes.pop(f"{task.task_id}_totp_cache", None)
                        attempt = None

            cache_key = f"{task.task_id}_totp_cache"
            cached_code = current_context.totp_codes.get(cache_key)
            if cached_code and attempt is not None and attempt.code_source == "external":
                cached_code = admit_external_code(cached_code)
                if cached_code is None:
                    current_context.totp_codes.pop(cache_key, None)
                else:
                    current_context.totp_codes[cache_key] = cached_code
            if (
                cached_code
                and rejection
                and hashlib.sha256(cached_code.encode()).hexdigest() == rejection.rejected_code_hash
            ):
                current_context.totp_codes.pop(cache_key, None)
                cached_code = None
            previous_secret = current_context.totp_codes.get(f"{task.task_id}_secret")
            secret_changed = bool(totp_secret and previous_secret and previous_secret != totp_secret)
            expected_digits = attempt.expected_digits if attempt else (external_candidate_digits or 6)
            code_source = attempt.code_source if attempt else ("external" if external_candidate_digits else None)
            if totp_secret and transient_from_seed:
                external_code = None
            if external_code:
                expected_digits = len(skyvern_context.strip_multi_field_totp_code_separators(external_code))
                code_source = "external"
            elif totp_secret and (
                transient_from_seed or attempt is None or attempt.code_source == "secret" or secret_changed
            ):
                parsed_totp = parse_totp_config(totp_secret)
                expected_digits = parsed_totp.digits if parsed_totp else 6
                code_source = "secret"
            elif code_source == "external" and cached_code:
                expected_digits = len(cached_code)
            if code_source == "external":
                external_code = external_code or cached_code

            group = _multi_field_totp_box_group(scraped_page, expected_digits)
            if group is None:
                if attempt or previous_secret or cached_code:
                    current_context.clear_multi_field_totp_state(task.task_id, restore_unverified_external=True)
                    if attempt and verification_code in (None, attempt.hint_code):
                        verification_code = current_context.totp_codes.get(task.task_id)
            elif code_source is not None:
                if attempt is not None and (
                    attempt.expected_digits != expected_digits or attempt.code_source != code_source or secret_changed
                ):
                    current_context.reset_attempt(task.task_id)
                    if attempt.expected_digits != expected_digits or secret_changed:
                        attempt.hint_code = None
                elif (
                    attempt is not None
                    and code_source == "external"
                    and external_code
                    and (
                        (cached_code and cached_code != external_code)
                        or (
                            attempt.filled_code_hash
                            and hashlib.sha256(external_code.encode()).hexdigest() != attempt.filled_code_hash
                        )
                    )
                ):
                    current_context.reset_attempt(task.task_id)

                if attempt is None:
                    attempt = MultiFieldTotpAttempt(group, expected_digits, code_source)
                    current_context.multi_field_totp[task.task_id] = attempt
                else:
                    attempt.box_element_ids = group
                    attempt.expected_digits = expected_digits
                    attempt.code_source = code_source
                attempt.credential_placeholders = frozenset(candidates)

                if totp_secret:
                    current_context.totp_codes[f"{task.task_id}_secret"] = totp_secret
                if code_source == "external" and external_code:
                    if (
                        current_context.totp_codes.get(cache_key) != external_code
                        or attempt.external_code_obtained_at is None
                    ):
                        attempt.external_code_obtained_at = time.time()
                    current_context.totp_codes[cache_key] = external_code
                cached_code = current_context.totp_codes.get(cache_key)
                if attempt.hint_code is None or attempt.hint_code == cached_code:
                    supplied_values = "\n".join(
                        [
                            task.navigation_goal or "",
                            task.data_extraction_goal or "",
                            json.dumps(task.navigation_payload),
                            cached_code or "",
                        ]
                    )
                    attempt.hint_code = None
                    for _ in range(8):
                        hint_code = _generate_multi_field_totp_hint(expected_digits)
                        if hint_code not in supplied_values:
                            attempt.hint_code = hint_code
                            break
                    if attempt.hint_code is None:
                        LOG.warning("Unable to choose a multi-field TOTP decoy", task_id=task.task_id)
                        current_context.clear_multi_field_totp_state(task.task_id)

        attempt = current_context.multi_field_totp.get(task.task_id)
        if attempt is not None and attempt.hint_code:
            current_context.register_secret_value(attempt.hint_code)
            cached_code = current_context.totp_codes.get(f"{task.task_id}_totp_cache")
            if attempt.code_source == "external":
                current_context.register_secret_value(cached_code)
            for real_code in (
                unsupported_inline_code,
                rejected_inline_code,
                external_code,
                cached_code,
                verification_code if transient_from_seed else None,
            ):
                if real_code:
                    final_navigation_payload = _replace_multi_field_totp_code(
                        final_navigation_payload, real_code, attempt.hint_code
                    )
            for value in _multi_field_totp_credential_entries(final_navigation_payload):
                value["totp"] = attempt.hint_code
            verification_code = attempt.hint_code
            if task.task_id in current_context.totp_codes:
                current_context.totp_codes[task.task_id] = attempt.hint_code

        current_context.typed_codes_in_parts.pop(task.task_id, None)
        if verification_code:
            if attempt is None:
                verification_code = _code_for_prompt(task, verification_code, scraped_page)
            if isinstance(final_navigation_payload, dict) and (
                attempt is not None or SPECIAL_FIELD_VERIFICATION_CODE not in final_navigation_payload
            ):
                final_navigation_payload[SPECIAL_FIELD_VERIFICATION_CODE] = verification_code
            elif (
                isinstance(final_navigation_payload, str)
                and SPECIAL_FIELD_VERIFICATION_CODE not in final_navigation_payload
            ):
                final_navigation_payload += "\n" + str({SPECIAL_FIELD_VERIFICATION_CODE: verification_code})
            elif isinstance(final_navigation_payload, list):
                verification_code_dict = str({SPECIAL_FIELD_VERIFICATION_CODE: verification_code})
                if verification_code_dict not in final_navigation_payload:
                    final_navigation_payload.append(verification_code_dict)
            elif final_navigation_payload is None:
                final_navigation_payload = {SPECIAL_FIELD_VERIFICATION_CODE: verification_code}
        # A carried code is owned by the planning round that polled it, not by this prompt: expiring
        # it here would send the step that finally has the code field back to the delivery source.
        if expire_verification_code and _unconsumed_otp_code(current_context, task.task_id) is None:
            current_context.pop_totp_code(task.task_id)
        mask_values = (
            current_context.multi_field_totp_mask_values.get(task.task_id, set())
            if rejection is not None or attempt is not None
            else current_context.multi_field_totp_prompt_values.get(task.task_id, set())
        )
        if rejection is not None or mask_values:
            hint = (attempt.hint_code if attempt else None) or (rejection.hint_code if rejection else None) or "*"
            final_navigation_payload = _replace_multi_field_totp_code(
                final_navigation_payload, None, hint, rejection=rejection, mask_values=mask_values
            )
        return final_navigation_payload

    async def _get_action_results(
        self, task: Task, current_step: Step | None = None, history_window: int | None = None
    ) -> str:
        if history_window is None:
            return json.dumps(await get_action_history(task=task, current_step=current_step))
        return json.dumps(await get_action_history(task=task, current_step=current_step, history_window=history_window))

    async def get_extracted_information_for_task(self, task: Task) -> dict[str, Any] | list | str | None:
        """
        Find the last successful ScrapeAction for the task and return the extracted information.
        """
        # TODO: make sure we can get extracted information with the ExtractAction change
        steps = await app.DATABASE.tasks.get_task_steps(
            task_id=task.task_id,
            organization_id=task.organization_id,
        )
        complete_action_content: str | None = None
        for step in reversed(steps):
            if step.status != StepStatus.completed:
                continue
            if not step.output or not step.output.actions_and_results:
                continue
            for action, action_results in step.output.actions_and_results:
                if action.action_type == ActionType.EXTRACT:
                    for action_result in action_results:
                        if action_result.success:
                            LOG.info(
                                "Extracted information for task",
                                extracted_information_type=type(action_result.data).__name__,
                                extracted_information_size=len(action_result.data)
                                if isinstance(action_result.data, (dict, list, str))
                                else None,
                            )
                            return skyvern_context.show_new_account_passwords(action_result.data)
                # For CUA-style engines, the model returns its answer
                # inside the CompleteAction's output field. Surface that as
                # extracted_information when no EXTRACT action result is found.
                if action.action_type == ActionType.COMPLETE and complete_action_content is None:
                    content = getattr(action, "output", None)
                    if content:
                        complete_action_content = content

        if complete_action_content:
            LOG.info("Using CompleteAction content as extracted information", task_id=task.task_id)
            return skyvern_context.show_new_account_passwords(complete_action_content)

        if task.data_extraction_goal:
            LOG.warning(
                "Failed to find extracted information for task",
                task_id=task.task_id,
            )
        return None

    async def get_failure_reason_for_task(self, task: Task) -> str:
        """
        Find the TerminateAction for the task and return the reasoning.
        TaskStatus.terminated requires a failure_reason (see validate_update), so this always
        returns a non-empty string even when no reasoning can be recovered.
        # TODO (kerem): Also return meaningful exceptions when we add them [WYV-311]
        """
        steps = await app.DATABASE.tasks.get_task_steps(
            task_id=task.task_id,
            organization_id=task.organization_id,
        )
        for step in reversed(steps):
            if step.status != StepStatus.completed:
                continue
            if not step.output:
                continue

            if step.output.actions_and_results:
                for action, action_results in step.output.actions_and_results:
                    if action.action_type == ActionType.TERMINATE:
                        return action.reasoning or "Task was terminated without a stated reason."

        LOG.error(
            "Failed to find failure reasoning for task",
            task_id=task.task_id,
        )
        return "Task was terminated, but Skyvern could not determine why."

    @traced(name="skyvern.agent.cleanup")
    async def clean_up_task(
        self,
        task: Task,
        last_step: Step,
        api_key: str | None = None,
        need_call_webhook: bool = True,
        close_browser_on_completion: bool = True,
        need_final_screenshot: bool = True,
        browser_session_id: str | None = None,
        download_suffix: str | None = None,
        list_files_before: list[str] | None = None,
        bundle_step_archives: bool = False,
        download_completion_pending: bool = False,
        completion_extracted_information: dict[str, Any] | list | str | None = None,
        download_completion_feedback: list[str] | None = None,
        download_artifact_baseline_count: int | None = 0,
        download_tally_baseline: DownloadTally | None = None,
        validate_claimed_type: bool = True,
        download_rejections: list[str] | None = None,
        download_completion_files: list[str] | None = None,
        target_site_download_baseline: Collection[str] | None = None,
    ) -> Task:
        cleanup_context = skyvern_context.current()
        # The task is over: a page-level handler finishing later must not raise a reload for the next task.
        with contained_effect("page reload owner release", task_id=task.task_id):
            await app.AGENT_FUNCTION.release_page_reload_owner(task=task)
        try:
            return await self._clean_up_task(
                task,
                last_step,
                api_key,
                need_call_webhook,
                close_browser_on_completion,
                need_final_screenshot,
                browser_session_id,
                download_suffix,
                list_files_before,
                bundle_step_archives=bundle_step_archives,
                download_completion_pending=download_completion_pending,
                completion_extracted_information=completion_extracted_information,
                download_completion_feedback=download_completion_feedback,
                download_artifact_baseline_count=download_artifact_baseline_count,
                download_tally_baseline=download_tally_baseline,
                validate_claimed_type=validate_claimed_type,
                download_rejections=download_rejections,
                download_completion_files=download_completion_files,
                target_site_download_baseline=target_site_download_baseline,
            )
        finally:
            if cleanup_context is not None:
                cleanup_context.consume_download_failures(task.task_id)
                cleanup_context.clear_download_popup_claims(task.task_id)
                # Workflow diagnostics are retained later, while the workflow context still owns the masking state.
                if task.workflow_run_id is None:
                    cleanup_context.clear_multi_field_totp_state(task.task_id)
                    cleanup_context.clear_multi_field_totp_rejection(task.task_id)
            if task.workflow_run_id is None:
                unstored_run_texts.forget([task.task_id])

    async def _clean_up_task(
        self,
        task: Task,
        last_step: Step,
        api_key: str | None = None,
        need_call_webhook: bool = True,
        close_browser_on_completion: bool = True,
        need_final_screenshot: bool = True,
        browser_session_id: str | None = None,
        download_suffix: str | None = None,
        list_files_before: list[str] | None = None,
        bundle_step_archives: bool = False,
        download_completion_pending: bool = False,
        completion_extracted_information: dict[str, Any] | list | str | None = None,
        download_completion_feedback: list[str] | None = None,
        download_artifact_baseline_count: int | None = 0,
        download_tally_baseline: DownloadTally | None = None,
        validate_claimed_type: bool = True,
        download_rejections: list[str] | None = None,
        download_completion_files: list[str] | None = None,
        target_site_download_baseline: Collection[str] | None = None,
    ) -> Task:
        # Keep the capture window alive through settle/finalize; only durable credit permits closing reservations.
        # The outer finally releases ownership on every terminal exit.
        _claim_context = skyvern_context.current()
        _download_popup_state_taken = False
        rejected_downloads = list(download_rejections or [])
        # Files the caller's complete-on-download seam already finalized; cleanup adds its own below.
        materialized_download_files = list(download_completion_files or [])
        materialized_sources: dict[str, str] = {}
        registered_download_names: set[str] = set()

        def _take_download_popup_state() -> tuple[list[Page], list[Page]]:
            """Exactly-once: detach the task listener and pop this task's strong claims + late candidates."""
            nonlocal _download_popup_state_taken
            if _download_popup_state_taken or _claim_context is None:
                return [], []
            _download_popup_state_taken = True
            return (
                _claim_context.take_download_popup_claims(task.task_id),
                _claim_context.take_download_popup_late_candidates(task.task_id),
            )

        _cleanup_span = otel_trace.get_current_span()
        # task_id, workflow_run_id auto-attached by @traced from SkyvernContext.
        _cleanup_span.set_attribute("close_browser_on_completion", bool(close_browser_on_completion))
        _cleanup_span.set_attribute("need_call_webhook", bool(need_call_webhook))
        _cleanup_span.set_attribute("need_final_screenshot", bool(need_final_screenshot))
        # refresh the task from the db to get the latest status
        try:
            refreshed_task = await app.DATABASE.tasks.get_task(
                task_id=task.task_id, organization_id=task.organization_id
            )
            if not refreshed_task:
                LOG.error("Failed to get task from db when clean up task", task_id=task.task_id)
                raise TaskNotFound(task_id=task.task_id)
        except Exception as e:
            LOG.exception(
                "Failed to get task from db when clean up task",
                task_id=task.task_id,
            )
            # Terminal-expiry: a DB-refresh failure must not leave the task listener/claim state armed.
            _take_download_popup_state()
            raise TaskNotFound(task_id=task.task_id) from e
        task = refreshed_task

        # Caches expire based on TTL (1 hour) or can be cleaned up via scheduled job
        # This allows multiple tasks with the same llm_key to share the same cache

        # log the task status as an event
        if not download_completion_pending:
            analytics.capture("skyvern-oss-agent-task-status", {"status": task.status})

        # Add task completion tag to trace
        if not download_completion_pending:
            otel_trace.get_current_span().set_attribute("task.completion_status", task.status.value)
        browser_state = None
        if need_final_screenshot:
            # Take one last screenshot and create an artifact before closing the browser to see the final state
            # We don't need the artifacts and send the webhook response directly only when there is an issue with the browser
            # initialization. In this case, we don't have any artifacts to send and we can't take final screenshots etc.
            # since the browser is not initialized properly or the proxy is not working.

            browser_state = _get_browser_state_for_cleanup(task)
            try:
                surface = await app.AGENT_FUNCTION.get_computer_surface(task)
            except Exception:
                # A targeted run this process never bound has no frame, and it never registered a hosted browser.
                surface = None
            # A browser task on a bound run ran in the machine's browser, so its final page is that browser's.
            if surface is not None and (_is_computer_use_task(task) or browser_state is None):
                browser_state = cast(BrowserState, SurfaceBrowserState(surface))
            if browser_state is not None:
                # get_working_page() is inside the try so a raise here cannot propagate and strand the
                # task listener/claim state armed (terminal-expiry promise).
                try:
                    if (
                        isinstance(browser_state, SurfaceBrowserState)
                        or await browser_state.get_working_page() is not None
                    ):
                        try:
                            screenshot = await browser_state.take_fullpage_screenshot()
                        except TimeoutError as e:
                            # Same capture-deadline conversion as record_artifacts_after_action; the write stays at error.
                            raise SkyvernPageAnalysisTimeout("Timed out taking the final screenshot") from e
                        await app.ARTIFACT_MANAGER.create_artifact(
                            step=last_step,
                            artifact_type=ArtifactType.SCREENSHOT_FINAL,
                            data=screenshot,
                        )
                except (TargetClosedError, ScreenshotTargetClosed):
                    LOG.warning(
                        "Failed to take screenshot before sending task response, page is closed",
                    )
                except SkyvernPageAnalysisTimeout:
                    LOG.warning("Timed out taking the final screenshot before sending task response, skipping it")
                except Exception:
                    LOG.exception("Failed to take screenshot before sending task response")

        artifact_outcome: Literal["registered", "partial", "failed", "unknown"] = "unknown"
        artifact_error: str | None = None
        artifact_failure_details: list[str] = []
        captured_file_count = 0
        registered_file_count = 0
        if task.organization_id:
            _tracer = otel_trace.get_tracer("skyvern")
            with traced_span(_tracer, "skyvern.agent.cleanup.save_downloaded_files") as _cl_save_span:
                apply_context_attrs(_cl_save_span)
                browser_state = _get_browser_state_for_cleanup(task)
                browser_context = browser_state.browser_context if browser_state is not None else None
                track_download_outcome = has_download_interceptor_for_context(browser_context)
                context = skyvern_context.current()
                finalization_run_id = (
                    resolve_run_download_id(context, fallback_run_id=task.workflow_run_id) or task.task_id
                )
                try:
                    # Keep both finalize and save inside a single timeout budget so a hung
                    # finalize call cannot block persistence forever; accept the trade-off
                    # that a very slow finalize on many files could crowd out save.
                    async with download_save_timeout():
                        async with settle_browser_downloads_for_context(browser_context):
                            pass
                        if list_files_before is not None and (
                            download_suffix or (validate_claimed_type and download_completion_pending)
                        ):
                            attempt_started_at = await get_download_retry_started_at(
                                task.organization_id, finalization_run_id
                            )
                            cleanup_recorded_files: list[str] = []
                            cleanup_finalized_files = await self._finalize_downloaded_files_for_task(
                                task,
                                organization_id=task.organization_id,
                                download_suffix=download_suffix,
                                list_files_before=list_files_before,
                                randomize_if_missing=False,
                                attempt_started_at=attempt_started_at,
                                recorded_into=cleanup_recorded_files,
                                materialized_sources=materialized_sources,
                                validate_claimed_type=validate_claimed_type and download_completion_pending,
                                rejected_into=rejected_downloads,
                            )
                            # Cleanup finalization is the second durable-credit seam: only when it proves a new
                            # file did the download land, so only then take the claims/late-candidates (now that
                            # any marker joining during settle/finalize has been recorded by the still-armed
                            # listener) and close the popups the download action opened.
                            if cleanup_finalized_files:
                                materialized_download_files.extend(cleanup_recorded_files)
                                cleanup_claims, cleanup_late_candidates = _take_download_popup_state()
                                await self._close_claimed_download_popups(
                                    task,
                                    browser_state,
                                    cleanup_claims,
                                    cleanup_late_candidates,
                                )
                        try:
                            await app.STORAGE.save_downloaded_files(
                                organization_id=task.organization_id,
                                run_id=finalization_run_id,
                            )
                        except DownloadSaveIncompleteError as exc:
                            # Session-artifact claiming below must still run for the files that saved.
                            LOG.warning(
                                "Some downloaded files were skipped during cleanup save",
                                task_id=task.task_id,
                                workflow_run_id=task.workflow_run_id,
                                skipped_file_count=len(exc.skipped_files),
                            )
                            artifact_outcome = "partial"
                            artifact_error = "storage_partial"
                            artifact_failure_details.extend(
                                f"Downloaded file {Path(file).name!r} could not be saved or registered."
                                for file in exc.skipped_files
                            )
                        # Reconcile session-scoped DOWNLOAD rows the watcher left unbound, so
                        # GET /v1/runs/{id} surfaces them (see the browser session download
                        # artifacts doc).
                        browser_session_id = context.browser_session_id if context else None
                        if browser_session_id and task.organization_id and finalization_run_id:
                            try:
                                rejected_session_uris = [
                                    uri for uri in rejected_downloads if uri.startswith(("s3://", "gs://"))
                                ]
                                claim_arguments: dict[str, Any] = {
                                    "run_id": finalization_run_id,
                                    "browser_session_id": browser_session_id,
                                    "organization_id": task.organization_id,
                                    "run_started_at": task.created_at,
                                }
                                if rejected_session_uris:
                                    claim_arguments["excluded_uris"] = rejected_session_uris
                                claimed = await app.DATABASE.artifacts.claim_session_download_artifacts_for_run(
                                    **claim_arguments
                                )
                                if claimed:
                                    LOG.debug(
                                        "Claimed session-scoped download artifacts for run",
                                        run_id=finalization_run_id,
                                        browser_session_id=browser_session_id,
                                        claimed=claimed,
                                    )
                            except Exception:
                                artifact_outcome = "partial"
                                artifact_error = "session_claim_failed"
                                LOG.warning(
                                    "Failed to claim session-scoped download artifacts for run",
                                    run_id=finalization_run_id,
                                    browser_session_id=browser_session_id,
                                    exc_info=True,
                                )
                        if track_download_outcome:
                            try:
                                download_artifacts = await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
                                    run_id=finalization_run_id,
                                    organization_id=task.organization_id,
                                    artifact_type=ArtifactType.DOWNLOAD,
                                )
                                # Local storage percent-encodes its file URIs; object-store URIs keep the raw key.
                                registered_download_names = {
                                    Path(
                                        parse_uri_to_path(artifact.uri)
                                        if artifact.uri.startswith("file://")
                                        else artifact.uri
                                    ).name
                                    for artifact in download_artifacts
                                    if artifact.uri
                                }
                                if download_artifact_baseline_count is None:
                                    artifact_outcome = artifact_outcome if artifact_outcome != "unknown" else "failed"
                                    artifact_error = artifact_error or "artifact_baseline_lookup_failed"
                                else:
                                    registered_file_count = max(
                                        0, len(download_artifacts) - download_artifact_baseline_count
                                    )
                                if artifact_outcome == "unknown":
                                    artifact_outcome = "registered"
                            except Exception:
                                if artifact_outcome == "unknown":
                                    artifact_outcome = "failed"
                                artifact_error = artifact_error or "artifact_lookup_failed"
                                LOG.warning(
                                    "Failed to read registered download artifact count",
                                    task_id=task.task_id,
                                    workflow_run_id=task.workflow_run_id,
                                )
                except asyncio.TimeoutError:
                    artifact_outcome = "failed"
                    artifact_error = "storage_timeout"
                    LOG.warning(
                        "Timeout to save downloaded files",
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                    )
                except Exception as save_error:
                    artifact_outcome = "failed"
                    artifact_error = "storage_failed"
                    if isinstance(save_error, DownloadCopyError):
                        artifact_failure_details.append(str(save_error))
                    LOG.warning(
                        "Failed to save downloaded files",
                        exc_info=True,
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                    )
                finally:
                    # Terminal-expiry for the download-popup lifecycle: after settle/finalize (even on a
                    # timeout/exception caught above, or the no-credit path), detach the listener and expire
                    # the claims/candidates exactly once. The credited close above already took them, so this
                    # is a no-op there; on every other path it expires without a destructive close.
                    _take_download_popup_state()
                    if track_download_outcome:
                        download_tally = download_tally_for_context(browser_context)
                        captured_file_count = download_tally.saved if download_tally is not None else 0
                        if download_tally is not None and download_tally_baseline is not None:
                            if download_tally.generation == download_tally_baseline.generation:
                                captured_file_count = max(0, captured_file_count - download_tally_baseline.saved)
                        recorded_outcome = record_download_artifact_outcome_for_context(
                            browser_context,
                            registered_file_count=registered_file_count,
                            outcome=artifact_outcome,
                            error=artifact_error,
                            captured_file_count=captured_file_count,
                        )
                        if recorded_outcome is not None:
                            artifact_outcome, artifact_error = recorded_outcome
                        unsolicited_download_error = consume_unsolicited_download_error_for_context(browser_context)
                        if unsolicited_download_error is not None:
                            try:
                                task = await app.DATABASE.tasks.update_task(
                                    task_id=task.task_id,
                                    organization_id=task.organization_id,
                                    errors=[unsolicited_download_error],
                                )
                            except Exception:
                                LOG.warning(
                                    "Failed to persist browser download error summary",
                                    task_id=task.task_id,
                                    workflow_run_id=task.workflow_run_id,
                                )

        download_context = skyvern_context.current()
        download_failure_reasons = (
            download_context.consume_download_failures(task.task_id) if download_context is not None else []
        )
        if download_completion_pending and not materialized_download_files:
            capture_state = _get_browser_state_for_cleanup(task)
            if download_capture_unavailable(capture_state.browser_context if capture_state is not None else None):
                download_failure_reasons.append(DOWNLOAD_CAPTURE_UNAVAILABLE_REASON)
        if download_completion_pending and task.status == TaskStatus.running:
            # A cell receipt already proved registration. A local file still needs an artifact after cleanup.
            retained_failure_reasons = drop_requested_download_failure_reasons(
                download_failure_reasons,
                materialized_a_file=any(
                    is_cell_download_copy(file) or Path(file).name in registered_download_names
                    for file in materialized_download_files
                ),
            )
            if len(retained_failure_reasons) != len(download_failure_reasons):
                LOG.warning(
                    "Dropped requested-download capture failures because a file landed for the same request",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    materialized_file_count=len(materialized_download_files),
                    dropped_count=len(download_failure_reasons) - len(retained_failure_reasons),
                )
            download_failure_reasons = retained_failure_reasons
            if artifact_outcome == "partial":
                if artifact_error == "artifact_count_mismatch":
                    download_failure_reasons.append(
                        f"Only {registered_file_count} of {captured_file_count} captured downloads were registered "
                        "as artifacts."
                    )
                elif artifact_error == "storage_partial":
                    download_failure_reasons.extend(
                        artifact_failure_details or ["One or more downloaded files could not be saved to storage."]
                    )
                elif artifact_error == "session_claim_failed":
                    download_failure_reasons.append("One or more downloaded files could not be registered.")
                else:
                    download_failure_reasons.append("One or more downloaded files could not be saved or registered.")
            elif artifact_outcome == "failed":
                if artifact_error == "artifact_baseline_lookup_failed":
                    download_failure_reasons.append(
                        "Could not establish the task's starting download-artifact baseline."
                    )
                elif artifact_error == "storage_timeout":
                    download_failure_reasons.append("Timed out while saving downloaded files.")
                else:
                    download_failure_reasons.extend(artifact_failure_details or ["Failed to save downloaded files."])
            download_failure_reasons = list(dict.fromkeys(download_failure_reasons))
            failure_reason = "; ".join(download_failure_reasons) if download_failure_reasons else None
            if failure_reason and download_completion_feedback is not None:
                download_completion_feedback.extend(download_failure_reasons)
            else:
                completion_status = TaskStatus.failed if failure_reason else TaskStatus.completed
                completion_updates: dict[str, Any] = {}
                extracted_information = (
                    completion_extracted_information
                    if completion_extracted_information is not None
                    else task.extracted_information
                )
                if extracted_information is not None:
                    completion_updates["extracted_information"] = extracted_information
                if failure_reason:
                    completion_updates["failure_reason"] = failure_reason
                    completion_updates["failure_category"] = app.AGENT_FUNCTION.classify_failure(
                        failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
                    )
                try:
                    task = await self.update_task(
                        task,
                        status=completion_status,
                        **completion_updates,
                    )
                except (TaskAlreadyTimeout, TaskAlreadyCanceled, InvalidTaskStatusTransition):
                    LOG.info(
                        "Download completion was finalized externally; keeping the existing task status",
                        task_id=task.task_id,
                    )
                    refreshed_task = await app.DATABASE.tasks.get_task(
                        task_id=task.task_id, organization_id=task.organization_id
                    )
                    if refreshed_task:
                        task = refreshed_task
                analytics.capture("skyvern-oss-agent-task-status", {"status": task.status})
                otel_trace.get_current_span().set_attribute("task.completion_status", task.status.value)

        # Terminal-expiry backstop for the org-less path (the credited/finally take above runs only inside the
        # `if task.organization_id:` block): detach the listener and expire any claims/candidates. Idempotent.
        _take_download_popup_state()

        task = await self._record_target_site_error(
            task,
            download_baseline=target_site_download_baseline
            if target_site_download_baseline is not None
            else list_files_before,
            registered_names=(registered_download_names or None) if task.workflow_run_id else None,
            materialized_sources=materialized_sources,
            browser_state=browser_state,
        )

        # Reaching this line means the download half has had its run: the save is wrapped in its own
        # try that swallows TimeoutError and Exception. Marked here rather than on entry because the
        # task refresh above raises TaskNotFound before the download half ever starts, and marking on
        # entry would let that raise suppress the recovery in execute_step and lose the download.
        _recording_context = skyvern_context.current()
        if _recording_context is not None:
            _recording_context.mark_cleanup_downloads_recorded(task.task_id)

        # Last point common to every terminal path, and late enough that the screenshot and
        # download work above has already given the billed speculative call time to land.
        await drain_speculative_persist_tasks(skyvern_context.current())
        # Before the workflow-run return below: the workflow closes that browser later, and a pooled operation still
        # running then would hit the closed page.
        await self.async_operation_pool.cancel_task(task.task_id)
        # if it's a task block from workflow run,
        # we don't need to close the browser, save browser artifacts, or call webhook
        if task.workflow_run_id:
            LOG.info(
                "Task is part of a workflow run, not sending a webhook response",
                sampling=True,
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
            )
            return task

        _tracer = otel_trace.get_tracer("skyvern")
        with traced_span(_tracer, "skyvern.agent.cleanup.browser_and_artifacts") as _cl_br_span:
            apply_context_attrs(_cl_br_span)
            har_evidence = await self.cleanup_browser_and_create_artifacts(
                close_browser_on_completion, last_step, task, browser_session_id=browser_session_id
            )
        # After the HAR closes and before the webhook, which rebuilds its payload from this task.
        diagnostic_cancelled = False
        try:
            task = await annotate_failed_task(task, har_evidence)
        except asyncio.CancelledError:
            # The diagnostic is optional; the terminal webhook below still goes out before the cancellation does.
            diagnostic_cancelled = True

        # Wait for all tasks to complete before generating the links for the artifacts
        with traced_span(_tracer, "skyvern.agent.cleanup.wait_for_upload") as _cl_wait_span:
            apply_context_attrs(_cl_wait_span)
            if bundle_step_archives:
                # The drain below writes one ZIP per step; a Task V3 block's turn steps share one on its block step.
                with contained_effect("task_v3 block archive flush", task_id=task.task_id):
                    await app.ARTIFACT_MANAGER.flush_task_step_archives_as_one(last_step)
            await app.ARTIFACT_MANAGER.wait_for_upload_aiotasks([task.task_id])

        # Before the webhook, so a caller acting on the run's completion already sees the
        # attached files gone. Tasks belonging to a workflow run returned above; their
        # attachments hang off the workflow run and are deleted by its own cleanup.
        await uploaded_file_service.delete_files_attached_to_run(run_id=task.task_id)

        if need_call_webhook:
            with traced_span(_tracer, "skyvern.agent.cleanup.webhook") as _cl_wh_span:
                apply_context_attrs(_cl_wh_span)
                with browser_session_artifact_system_read():
                    await self.execute_task_webhook(task=task, api_key=api_key)
        if diagnostic_cancelled:
            raise asyncio.CancelledError

        return task

    async def execute_task_webhook(
        self,
        task: Task,
        api_key: str | None,
        enable_retries: bool = True,
    ) -> None:
        if not api_key:
            LOG.warning(
                "Request has no api key. Not sending task response",
                task_id=task.task_id,
            )
            return

        if not task.webhook_callback_url:
            LOG.warning(
                "Task has no webhook callback url. Not sending task response",
                task_id=task.task_id,
            )
            return

        if task.organization_id:
            api_key = await app.DATABASE.organizations.resolve_webhook_signing_secret(task.organization_id, api_key)
            if not api_key:
                LOG.warning(
                    "No API key available for task webhook signature. Not sending task response",
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                )
                return

        # Strip whitespace from the webhook URL to handle user input with leading/trailing spaces
        task.webhook_callback_url = task.webhook_callback_url.strip()

        last_step = await app.DATABASE.tasks.get_latest_step(task.task_id, organization_id=task.organization_id)

        task_response = await self.build_task_response(task=task, last_step=last_step)
        # try to build the new TaskRunResponse for backward compatibility
        task_run_response_json: str | None = None
        try:
            run_response = await run_service.get_run_response(
                run_id=task.task_id,
                organization_id=task.organization_id,
                need_browser_log=False,
                need_final_screenshot=False,
            )
            if run_response is not None:
                task_run_response_json = run_response.model_dump_json(exclude={"run_request"})

            # send task_response to the webhook callback url
            payload_json = task_response.model_dump_json(exclude={"request"})
            payload_dict = json.loads(payload_json)
            if task_run_response_json:
                payload_dict.update(json.loads(task_run_response_json))

            signed_data = generate_skyvern_webhook_signature(payload=payload_dict, api_key=api_key)

            LOG.info(
                "Sending task response to webhook callback url",
                task_id=task.task_id,
                webhook_callback_url=task.webhook_callback_url,
                webhook_timestamp=signed_data.headers.get("x-skyvern-timestamp"),
            )

            try:
                resp = await deliver_webhook_with_retries(
                    url=task.webhook_callback_url,
                    payload=signed_data.signed_payload,
                    headers=signed_data.headers,
                    timeout_seconds=30.0,
                    organization_id=task.organization_id,
                    run_id=task.task_id,
                    max_attempts=WEBHOOK_DELIVERY_MAX_ATTEMPTS if enable_retries else 1,
                )
            except Exception as delivery_error:
                failure_reason = stored_no_response_failure_reason(task.organization_id, delivery_error)
                status_code = status_code_from_exception(delivery_error)
                LOG.warning(
                    "Task webhook delivery failed after attempting delivery",
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    error=describe_delivery_error(delivery_error),
                    status_code=status_code,
                    error_reason=format_http_log_reason(status_code) if status_code is not None else failure_reason,
                    exc_info=True,
                )
                try:
                    await app.DATABASE.tasks.update_task(
                        task_id=task.task_id,
                        organization_id=task.organization_id,
                        webhook_failure_reason=failure_reason,
                    )
                except Exception:
                    LOG.warning(
                        "Failed to record task webhook delivery error",
                        task_id=task.task_id,
                        exc_info=True,
                    )
                raise
            if resp.status_code >= 200 and resp.status_code < 300:
                LOG.info(
                    "Webhook sent successfully",
                    sampling=True,
                    task_id=task.task_id,
                    resp_code=resp.status_code,
                    resp_body_bytes=len(resp.content),
                )
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    webhook_failure_reason="",
                )
            else:
                resp_text = await aiohttp_helper.decode_response_text_off_loop(
                    resp.headers.get("content-type", ""), resp.content
                )
                failure_reason = stored_http_failure_reason(task.organization_id, resp.status_code, resp_text)
                LOG.info(
                    "Webhook failed",
                    task_id=task.task_id,
                    resp_code=resp.status_code,
                    resp_body_bytes=len(resp.content),
                    status_code=resp.status_code,
                    error_reason=format_http_log_reason(resp.status_code),
                )
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    webhook_failure_reason=failure_reason,
                )
        except Exception as e:
            raise FailedToSendWebhook(task_id=task.task_id) from e

    async def build_task_response(
        self,
        task: Task,
        last_step: Step | None = None,
        failure_reason: str | None = None,
        need_browser_log: bool = False,
        step_count: int | None = None,
        *,
        need_final_screenshot: bool = True,
    ) -> TaskResponse:
        access = await browser_session_artifact_access(
            task.organization_id,
            session_ids=[task.browser_session_id],
            workflow_run_id=task.workflow_run_id,
            runnable_ids=[task.task_id],
        )
        child_access = (
            await child_run_artifact_access(task.organization_id, task.workflow_run_id)
            if task.workflow_run_id
            else access
        )
        descendant_denied = bool(task.workflow_run_id and not child_access.allowed)
        if descendant_denied:
            access = child_access
            if failure_reason is not None:
                failure_reason = REDACTED_ARTIFACT
        artifacts_accessible = access.allowed
        # no last step means the task didn't start, so we don't have any other artifacts
        if last_step is None:
            if descendant_denied:
                task = redact_descendant_entity(task, preserve=TASK_V1_METADATA)
            response = task.to_task_response(failure_reason=failure_reason, step_count=step_count)
            if not artifacts_accessible:
                response.errors = task.errors
            return access.redact_output(response)

        # Read the task before its files: a final status read after them could come with a list from before the save.
        task_from_db = await app.DATABASE.tasks.get_task(task_id=task.task_id, organization_id=task.organization_id)
        if not task_from_db:
            LOG.error("Failed to get task from db when sending task response")
            raise TaskNotFound(task_id=task.task_id)

        screenshot_url = None
        recording_url = None
        recording_archived = False
        browser_console_log_url: str | None = None
        latest_action_screenshot_urls: list[str] | None = None
        downloaded_files: list[FileInfo] | None = None

        status_link_capture = run_status_link_capture.get()
        links_by_url: dict[str, ArtifactLink] | None = (
            {}
            if artifacts_accessible and (status_link_capture is not None or request_reads.get() is not None)
            else None
        )
        with defer_file_link_issuance(links_by_url):
            # get the artifact of the screenshot and get the screenshot_url
            if need_final_screenshot and artifacts_accessible:
                screenshot_artifact = await app.DATABASE.artifacts.get_artifact(
                    task_id=task.task_id,
                    step_id=last_step.step_id,
                    artifact_type=ArtifactType.SCREENSHOT_FINAL,
                    organization_id=task.organization_id,
                )
                if screenshot_artifact:
                    screenshot_url = await app.ARTIFACT_MANAGER.get_share_link(screenshot_artifact)

            # Get recording url from browser session first,
            # if not found, get the recording url from the first step
            recording_artifact = None
            if artifacts_accessible and task.browser_session_id:
                try:
                    async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                        with defer_file_link_issuance():
                            recordings = await app.STORAGE.get_shared_recordings_in_browser_session(
                                organization_id=task.organization_id,
                                browser_session_id=task.browser_session_id,
                            )
                        # FIXME: we only support one recording for now
                        recording_url = recordings[0].url if recordings else None
                        if recording_url:
                            note_returned_file_links(
                                "browser_session",
                                task.browser_session_id,
                                ArtifactType.RECORDING,
                                ((recording_url, recordings[0].artifact_id),),
                            )
                except asyncio.TimeoutError:
                    LOG.warning("Timeout getting recordings", browser_session_id=task.browser_session_id)

            if artifacts_accessible and recording_url is None:
                first_step = await app.DATABASE.tasks.get_first_step(
                    task_id=task.task_id, organization_id=task.organization_id
                )
                if first_step:
                    recording_artifact = await app.DATABASE.artifacts.get_artifact(
                        task_id=task.task_id,
                        step_id=first_step.step_id,
                        artifact_type=ArtifactType.RECORDING,
                        organization_id=task.organization_id,
                    )
                    if recording_artifact:
                        recording_archived = await app.ARTIFACT_MANAGER.is_recording_archived(recording_artifact)
                        if not recording_archived:
                            recording_url = await app.ARTIFACT_MANAGER.get_share_link(recording_artifact)

            # get the artifact of the last TASK_RESPONSE_ACTION_SCREENSHOT_COUNT screenshots and get the screenshot_url
            if artifacts_accessible:
                latest_action_screenshot_artifacts = await app.DATABASE.artifacts.get_latest_n_artifacts(
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    artifact_types=[ArtifactType.SCREENSHOT_ACTION],
                    n=settings.TASK_RESPONSE_ACTION_SCREENSHOT_COUNT,
                )
                if latest_action_screenshot_artifacts:
                    raw_urls = await app.ARTIFACT_MANAGER.get_share_links_with_bundle_support(
                        latest_action_screenshot_artifacts
                    )
                    filtered_urls = [url for url in raw_urls if url is not None]
                    latest_action_screenshot_urls = filtered_urls if filtered_urls else None

            if artifacts_accessible and task.organization_id:
                download_run_id = (
                    resolve_run_download_id(skyvern_context.current(), fallback_run_id=task.workflow_run_id)
                    or task.task_id
                )
                # Listing and the PDF comparison share one download budget instead of each getting a full one.
                comparison = ResponseComparison()
                try:
                    async with asyncio.timeout_at(comparison.deadline):
                        with defer_file_link_issuance():
                            downloaded_files = await app.STORAGE.get_downloaded_files(
                                organization_id=task.organization_id,
                                run_id=download_run_id,
                            )
                except asyncio.TimeoutError:
                    LOG.warning(
                        "Timeout to get downloaded files",
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                    )
                except Exception:
                    LOG.warning(
                        "Failed to get downloaded files",
                        exc_info=True,
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                    )
                if downloaded_files and len(downloaded_files) > 1:
                    downloaded_files = await app.WORKFLOW_SERVICE.unique_task_pdf_file_infos(
                        downloaded_files, task, download_run_id, comparison
                    )
                if downloaded_files:
                    note_returned_file_links(
                        "task",
                        task.task_id,
                        ArtifactType.DOWNLOAD,
                        ((file_info.url, file_info.artifact_id) for file_info in downloaded_files),
                    )

            if need_browser_log and artifacts_accessible:
                browser_console_log = await app.DATABASE.artifacts.get_latest_artifact(
                    task_id=task.task_id,
                    artifact_types=[ArtifactType.BROWSER_CONSOLE_LOG],
                    organization_id=task.organization_id,
                )
                if browser_console_log:
                    browser_console_log_url = await app.ARTIFACT_MANAGER.get_share_link(browser_console_log)

        task = redact_descendant_entity(task_from_db, preserve=TASK_V1_METADATA) if descendant_denied else task_from_db
        response = task.to_task_response(
            action_screenshot_urls=latest_action_screenshot_urls,
            screenshot_url=screenshot_url,
            recording_url=recording_url,
            recording_archived=recording_archived,
            browser_console_log_url=browser_console_log_url,
            downloaded_files=downloaded_files,
            failure_reason=failure_reason,
            step_count=step_count,
        )
        if not artifacts_accessible:
            response.errors = task.errors
        response = access.redact_output(response)
        if links_by_url and task.organization_id:
            returned_urls = (
                response.screenshot_url,
                response.recording_url,
                response.browser_console_log_url,
                *(response.action_screenshot_urls or ()),
                *(file.url for file in response.downloaded_files or ()),
                *(response.downloaded_file_urls or ()),
            )
            retained = {
                artifact_link_digest(url): links_by_url[url] for url in returned_urls if url and url in links_by_url
            }
            if retained:
                links = RunStatusLinks(task.organization_id, MappingProxyType(retained))
                if status_link_capture is not None:
                    status_link_capture.links = links
                else:
                    principal = get_request_principal()
                    note_run_status_links(links, principal.organization_id if principal else None, returned_urls)
        return response

    async def cleanup_browser_and_create_artifacts(
        self,
        close_browser_on_completion: bool,
        last_step: Step,
        task: Task,
        browser_session_id: str | None = None,
    ) -> HarEvidence:
        """
        Developer notes: we should not expect any exception to be raised here.
        This function should handle exceptions gracefully.
        If errors are raised and not caught inside this function, please catch and handle them.
        """
        # We need to close the browser even if there is no webhook callback url or api key
        browser_state = await app.BROWSER_MANAGER.cleanup_for_task(
            task.task_id,
            close_browser_on_completion,
            browser_session_id,
            task.organization_id,
        )
        if browser_state and not app.AGENT_FUNCTION.may_record_runs(task.organization_id):
            return HarEvidence.unavailable(HarEvidenceAvailability.not_collected)
        if browser_state:
            # Only remux via ffmpeg when the browser was actually closed — otherwise
            # the recording file is still open (persistent/remote sessions) and the
            # remux would fail on the partial container anyway.
            video_artifacts = await app.BROWSER_MANAGER.get_video_artifacts(
                task_id=task.task_id, browser_state=browser_state, finalize=close_browser_on_completion
            )
            LOG.debug("Uploading video artifacts", number_of_video_artifacts=len(video_artifacts))
            for video_artifact in video_artifacts:
                if video_artifact.video_artifact_id:
                    registered_video_path = video_artifact.video_path
                    if registered_video_path and not os.path.exists(registered_video_path):
                        # The local file is gone (path raced teardown) so get_video_artifacts could not
                        # refresh the cached bytes; writing them would clobber the newer streamed prefix.
                        LOG.info(
                            "Registered recording path missing; preserving latest stored prefix",
                            task_id=task.task_id,
                            organization_id=task.organization_id,
                            video_artifact_id=video_artifact.video_artifact_id,
                            video_path=registered_video_path,
                        )
                        continue
                    try:
                        # Only a true terminal finalize (browser closed -> recording complete) may
                        # supersede queued prefixes. On an intermediate cleanup the recording is still
                        # growing and its prefixes are still legitimately being streamed, so sealing the
                        # live key would kill per-step visibility (see manager.update_artifact_data).
                        if video_artifact.video_file_extension:
                            await app.ARTIFACT_MANAGER.update_artifact_data(
                                artifact_id=video_artifact.video_artifact_id,
                                organization_id=task.organization_id,
                                data=video_artifact.video_data,
                                file_extension=video_artifact.video_file_extension,
                                supersede_queued_prefixes=close_browser_on_completion,
                            )
                        else:
                            await app.ARTIFACT_MANAGER.update_artifact_data(
                                artifact_id=video_artifact.video_artifact_id,
                                organization_id=task.organization_id,
                                data=video_artifact.video_data,
                                supersede_queued_prefixes=close_browser_on_completion,
                            )
                    except Exception:
                        LOG.warning(
                            "Failed to upload task video artifact",
                            task_id=task.task_id,
                            organization_id=task.organization_id,
                            video_artifact_id=video_artifact.video_artifact_id,
                            exc_info=True,
                        )
                    continue

                video_path = video_artifact.video_path
                if video_artifact.video_data:
                    if video_artifact.video_file_extension:
                        video_artifact.video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=last_step,
                            artifact_type=ArtifactType.RECORDING,
                            data=video_artifact.video_data,
                            file_extension=video_artifact.video_file_extension,
                        )
                    else:
                        video_artifact.video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=last_step,
                            artifact_type=ArtifactType.RECORDING,
                            data=video_artifact.video_data,
                        )
                elif video_path and os.path.exists(video_path):
                    if video_artifact.video_file_extension:
                        video_artifact.video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=last_step,
                            artifact_type=ArtifactType.RECORDING,
                            path=video_path,
                            file_extension=video_artifact.video_file_extension,
                        )
                    else:
                        video_artifact.video_artifact_id = await app.ARTIFACT_MANAGER.create_artifact(
                            step=last_step,
                            artifact_type=ArtifactType.RECORDING,
                            path=video_path,
                        )
                else:
                    continue

            redaction_enabled = app.WORKFLOW_CONTEXT_MANAGER.artifact_redaction_enabled(task.workflow_run_id)
            # Opted-out runs still floor runtime-resolved secrets (e.g. verification codes) out of
            # browser diagnostics, matching the workflow-finalization sites.
            secret_values = (
                app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(task.workflow_run_id)
                if redaction_enabled
                else app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts()
            )
            should_redact = (
                redaction_enabled or bool(secret_values) or bool(skyvern_context.multi_field_totp_masking_task_ids())
            )

            har_data = await app.BROWSER_MANAGER.get_har_data(task_id=task.task_id, browser_state=browser_state)
            # An earlier run of the same session may have left a saved credential on the page.
            saved_values = app.WORKFLOW_CONTEXT_MANAGER.shared_browser_secret_values(
                browser_state, task.workflow_run_id
            )
            if should_redact or saved_values:
                har_data = await asyncio.to_thread(redact_har_bytes, har_data, secret_values, saved_values=saved_values)
            if settings.SKYVERN_SUBMISSION_SIGNAL_SHADOW:
                submission_shadow.schedule_submission_signal_shadow(
                    har_data=har_data,
                    browser_state=browser_state,
                    last_step=last_step,
                    task=task,
                    browser_session_id=browser_session_id,
                )
            har_evidence = HarEvidence.unavailable(HarEvidenceAvailability.har_missing)
            if har_data:
                try:
                    har_evidence = await app.AGENT_FUNCTION.on_run_har_captured(
                        browser_state=browser_state,
                        har_data=har_data,
                        organization_id=task.organization_id,
                        workflow_run_id=task.workflow_run_id,
                        task_id=task.task_id,
                        browser_session_id=browser_session_id or task.browser_session_id,
                    )
                except Exception:
                    har_evidence = HarEvidence.unavailable(HarEvidenceAvailability.parse_error)
                    LOG.warning("Failed to hand the run HAR to post-run processing", exc_info=True)
            LOG.debug("Uploading har data", har_size=len(har_data))

            browser_log = await app.BROWSER_MANAGER.get_browser_console_log(
                task_id=task.task_id, browser_state=browser_state
            )
            if should_redact:
                browser_log = await asyncio.to_thread(redact_console_log_bytes, browser_log, secret_values)
            LOG.debug("Uploading browser log", browser_log_size=len(browser_log))

            trace_data: bytes | None = None
            if browser_state.browser_context and browser_state.browser_artifacts.traces_dir:
                trace_path = f"{browser_state.browser_artifacts.traces_dir}/{task.task_id}.zip"
                try:
                    with open(trace_path, "rb") as f:
                        trace_data = f.read()
                except Exception:
                    LOG.warning("Failed to read trace file", trace_path=trace_path, exc_info=True)

            task_archive_entries: dict[str, tuple[ArtifactType, bytes]] = {}
            if har_data:
                task_archive_entries["har.har"] = (ArtifactType.HAR, har_data)
            if browser_log:
                task_archive_entries["browser_console.log"] = (ArtifactType.BROWSER_CONSOLE_LOG, browser_log)
            if trace_data:
                task_archive_entries["trace.zip"] = (ArtifactType.TRACE, trace_data)
            if task_archive_entries:
                await app.ARTIFACT_MANAGER.create_task_archive(
                    step=last_step,
                    entries=task_archive_entries,
                )
            return har_evidence
        LOG.warning(
            "BrowserState is missing before sending response to webhook_callback_url",
            web_hook_url=task.webhook_callback_url,
        )
        return HarEvidence.unavailable(HarEvidenceAvailability.not_collected)

    async def update_step(
        self,
        step: Step,
        status: StepStatus | None = None,
        output: AgentStepOutput | None = None,
        is_last: bool | None = None,
        retry_index: int | None = None,
    ) -> Step:
        step.validate_update(status, output, is_last)
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if output is not None:
            updates["output"] = output
        if is_last is not None:
            updates["is_last"] = is_last
        if retry_index is not None:
            updates["retry_index"] = retry_index
        update_comparison = {
            key: {"old": getattr(step, key), "new": value}
            for key, value in updates.items()
            if getattr(step, key) != value and key != "output"
        }
        LOG.debug(
            "Updating step in db",
            diff=update_comparison,
        )

        # Track step duration when step is completed or failed
        if status in [StepStatus.completed, StepStatus.failed]:
            duration_seconds = (datetime.now(UTC) - step.created_at.replace(tzinfo=UTC)).total_seconds()
            context = skyvern_context.current()
            engine = context.engine if context and context.task_id == step.task_id else None
            LOG.info(
                "Step duration metrics",
                duration_seconds=duration_seconds,
                step_status=status,
                organization_id=step.organization_id,
                engine=engine.value if engine else None,
                model=step.last_llm_model,
            )

        await save_step_logs(step.step_id)

        return await app.DATABASE.tasks.update_step(
            task_id=step.task_id,
            step_id=step.step_id,
            organization_id=step.organization_id,
            write_authority_for_run=run_write_authority,
            **updates,
        )

    async def update_task(
        self,
        task: Task,
        status: TaskStatus,
        extracted_information: dict[str, Any] | list | str | None = None,
        failure_reason: str | None = None,
        webhook_failure_reason: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        failure_category: list[dict[str, Any]] | None = None,
    ) -> Task:
        updated_task, _ = await self._update_task_and_return_transition(
            task,
            status,
            extracted_information=extracted_information,
            failure_reason=failure_reason,
            webhook_failure_reason=webhook_failure_reason,
            errors=errors,
            failure_category=failure_category,
        )
        return updated_task

    async def update_task_for_cancel(
        self,
        task: Task,
        audit_actor: RequestPrincipal | None = None,
        on_transition: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[Task, bool]:
        return await self._update_task_and_return_transition(
            task, TaskStatus.canceled, audit_actor=audit_actor, on_transition=on_transition
        )

    async def _save_downloads_before_final_status(self, task: Task) -> None:
        """Whoever polls a standalone task reads its files at the first final status, so they must be saved by then.
        Never changes the task's result: cleanup saves once more and reports what failed."""
        context = skyvern_context.current()
        run_id = resolve_run_download_id(context) or task.task_id
        try:
            browser_state = _get_browser_state_for_cleanup(task)
            browser_context = browser_state.browser_context if browser_state else None
            async with download_save_timeout():
                try:
                    # Half of the time stays for the save itself, also when a download never ends.
                    async with asyncio.timeout(SAVE_DOWNLOADED_FILES_TIMEOUT / 2):
                        async with settle_browser_downloads_for_context(browser_context, keep_producers=True):
                            pass
                        # A page can start the next download during the wait.
                        download_dir = get_path_for_workflow_download_directory(run_id)
                        while list_downloading_files_in_directory(download_dir):
                            await check_downloading_files_and_wait_for_download_to_complete(
                                download_dir, task.organization_id
                            )
                except TimeoutError:
                    LOG.warning("A download is still running, saving the finished files", task_id=task.task_id)
                with contextlib.suppress(DownloadSaveIncompleteError):
                    await app.STORAGE.save_downloaded_files(organization_id=task.organization_id, run_id=run_id)
                if context and context.browser_session_id:
                    await app.DATABASE.artifacts.claim_session_download_artifacts_for_run(
                        run_id=run_id,
                        browser_session_id=context.browser_session_id,
                        organization_id=task.organization_id,
                        run_started_at=task.created_at,
                    )
        except Exception:
            LOG.warning("Failed to save downloaded files before the final status", task_id=task.task_id, exc_info=True)

    async def _update_task_and_return_transition(
        self,
        task: Task,
        status: TaskStatus,
        extracted_information: dict[str, Any] | list | str | None = None,
        failure_reason: str | None = None,
        webhook_failure_reason: str | None = None,
        errors: list[dict[str, Any]] | None = None,
        failure_category: list[dict[str, Any]] | None = None,
        *,
        audit_actor: RequestPrincipal | None = None,
        on_transition: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[Task, bool]:
        saves_downloads_first = task.workflow_run_id is None and status.is_final() and status != TaskStatus.canceled
        if saves_downloads_first:
            await self._save_downloads_before_final_status(task)

        # refresh task from db to get the latest status
        task_from_db = await app.DATABASE.tasks.get_task(task_id=task.task_id, organization_id=task.organization_id)
        if task_from_db:
            task = task_from_db

        # Enrich only the stored terminal reason; callers classify the original before this seam.
        if status in (TaskStatus.failed, TaskStatus.terminated) and failure_reason is not None:
            failure_reason = await self._enrich_failure_reason_with_download_status(task, failure_reason)

        task.validate_update(status, extracted_information, failure_reason)
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if extracted_information is not None:
            updates["extracted_information"] = extracted_information
        if failure_reason is not None:
            updates["failure_reason"] = failure_reason
        if errors is not None:
            updates["errors"] = errors
        if failure_category is not None:
            updates["failure_category"] = failure_category
        # Only the status comes from a fixed list. The other fields hold run content, so they are logged by shape.
        update_comparison = {
            key: {"old": getattr(task, key), "new": value}
            if key == "status"
            else {"old": llm_response_log_metadata(getattr(task, key)), "new": llm_response_log_metadata(value)}
            for key, value in updates.items()
            if getattr(task, key) != value
        }

        # Track task duration when task is completed, failed, or terminated
        if status in [TaskStatus.completed, TaskStatus.failed, TaskStatus.terminated]:
            start_time = task.started_at.replace(tzinfo=UTC) if task.started_at else task.created_at.replace(tzinfo=UTC)
            duration_seconds = (datetime.now(UTC) - start_time).total_seconds()
            queued_seconds = (start_time - task.created_at.replace(tzinfo=UTC)).total_seconds()
            # Best-effort engine discriminator (SKY-15499): a bare task's own task_runs row is exact;
            # a workflow-block task has no task_runs row, so its block row's RESOLVED engine is the
            # source. Telemetry only — a failed lookup must not touch the terminal update.
            task_run_type: str | None = None
            try:
                if task.workflow_run_id is None:
                    run = await app.DATABASE.tasks.get_run(task.task_id, organization_id=task.organization_id)
                    task_run_type = str(run.task_run_type) if run else None
                else:
                    block_engine = await app.DATABASE.observer.get_workflow_run_block_engine_by_task_id(
                        task.task_id, organization_id=task.organization_id
                    )
                    task_run_type = _RUN_TYPE_BY_ENGINE.get(block_engine) if block_engine else None
            except Exception:
                LOG.warning("task_run_type resolution for duration metrics failed", task_id=task.task_id, exc_info=True)
            run_engine = _ENGINE_BY_RUN_TYPE.get(task_run_type) if task_run_type else None
            context = skyvern_context.current()
            if context and context.task_id == task.task_id and context.engine:
                run_engine = context.engine
            LOG.info(
                "Task duration metrics",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                duration_seconds=duration_seconds,
                queued_seconds=queued_seconds,
                task_status=status,
                organization_id=task.organization_id,
                failure_reason=skyvern_context.mask_multi_field_totp_data(failure_reason, task_id=task.task_id),
                task_run_type=task_run_type,
                engine=run_engine.value if run_engine else None,
            )
        await save_task_logs(task.task_id)
        LOG.info(
            "Updating task in db",
            task_id=task.task_id,
            diff=skyvern_context.mask_multi_field_totp_data(update_comparison, task_id=task.task_id),
            sampling=True,
        )
        registered_run_id = task.workflow_run_id or task.task_id
        final_write_blocked = False
        if status.is_final():
            final_write_blocked = await run_lease_final_write_blocked(registered_run_id)
        elif await run_lease_lost(registered_run_id):
            latest_task = await app.DATABASE.tasks.get_task(task_id=task.task_id, organization_id=task.organization_id)
            return latest_task or task, False
        if status == TaskStatus.canceled:
            completion = asyncio.create_task(
                app.DATABASE.tasks.update_task_and_claim_finish_for_cancel(
                    task.task_id,
                    organization_id=task.organization_id,
                    audit_actor=audit_actor,
                    failure_reason=failure_reason,
                    errors=errors,
                    extracted_information=extracted_information,
                    webhook_failure_reason=webhook_failure_reason,
                )
            )
            try:
                updated_task, finish_claimed, status_changed = await asyncio.shield(completion)
            except CancelledError:
                await asyncio.shield(completion)
                raise
            if status_changed and on_transition is not None:
                await on_transition()
        else:
            updated_task, finish_claimed = await app.DATABASE.tasks.update_task_and_claim_finish(
                task.task_id,
                organization_id=task.organization_id,
                keep_final_status=final_write_blocked or saves_downloads_first,
                **updates,
            )
            status_changed = False
            if saves_downloads_first and updated_task.status == TaskStatus.canceled:
                raise TaskAlreadyCanceled(new_status=status, task_id=task.task_id)
        if final_write_blocked and updated_task.status != status:
            return updated_task, status_changed
        if status.is_final():
            note_run_finalized(task.task_id)
        # Minutes emit only when THIS write atomically flipped finished_at from NULL
        # -- the shared claim every task_v1 finalizer rides -- so a concurrent
        # finalizer (the stuck-task sweep's CAS, the temporal timeout activity, a
        # retried write) cannot double-count the run. Both the duration and the
        # exclusion come from the post-claim row, never the entry read: a worker can
        # stamp started_at between the two, and the stale read would bill that
        # compute as never_started.
        if updated_task.workflow_run_id is None:
            if updated_task.status.is_final():
                await app.AGENT_FUNCTION.on_run_target_terminal(
                    organization_id=updated_task.organization_id, run_id=updated_task.task_id, run_kind="task"
                )
            if finish_claimed:
                if updated_task.started_at and updated_task.finished_at:
                    await app.AGENT_FUNCTION.record_run_duration(
                        run_type="task_v1",
                        status=str(status),
                        duration_seconds=(updated_task.finished_at - updated_task.started_at).total_seconds(),
                    )
                else:
                    # Never started: no compute, but export the exclusion.
                    await app.AGENT_FUNCTION.record_run_duration(
                        run_type="task_v1",
                        status=str(status),
                        duration_seconds=0.0,
                        excluded_reason="never_started",
                    )
            # Keyed on the persisted status, not finish_claimed: a sweep can claim the finish with
            # timed_out before the agent's completed write lands, and the org-level milestone claim
            # inside the hook is what makes repeats a no-op.
            if updated_task.status == TaskStatus.completed:
                await app.AGENT_FUNCTION.on_task_completed(
                    organization_id=updated_task.organization_id,
                    task_id=updated_task.task_id,
                    status=updated_task.status,
                )
        return updated_task, status_changed

    async def _maybe_retry_multi_field_totp_after_rejection(
        self,
        task: Task,
        step: Step,
        page: Page | None,
        scraped_page: ScrapedPage | None,
        reasoning: str | None,
        failure_categories: list[dict[str, Any]] | None = None,
        speculative_task: asyncio.Task[SpeculativePlan | None] | None = None,
        *,
        speculative_deadline: float | None = None,
        source: Literal["planned", "periodic"] = "planned",
        matched_error_reasoning: Sequence[str] = (),
        intention: str | None = None,
        response: str | None = None,
    ) -> RetryOutcome:
        log_context: MultiFieldTotpLogContext = {
            "task_id": task.task_id,
            "workflow_run_id": task.workflow_run_id,
            "step_id": step.step_id,
        }

        def skipped(reason: str, error: Exception | None = None) -> RetryOutcome:
            LOG.info(
                "Multi-field TOTP retry skipped",
                reason=reason,
                source=source,
                error_type=type(error).__name__ if error is not None else None,
                **log_context,
            )
            return RetryOutcome.NO_RETRY

        def unable_to_resubmit(reason: str, error: Exception | None = None) -> RetryOutcome:
            LOG.info(
                "Multi-field TOTP unable to resubmit",
                reason=reason,
                error_type=type(error).__name__ if error is not None else None,
                **log_context,
            )
            return skipped(reason, error)

        if not reasoning:
            return skipped("no_reasoning")
        context = skyvern_context.ensure_context()
        previous_rejection = context.multi_field_totp_rejections.get(task.task_id)
        attempt = context.multi_field_totp.get(task.task_id)
        if attempt is not None and attempt.code_source == "external":
            use = context.external_otp_uses.get(task.task_id)
            if use is not None and use.terminal_reasoning is None:
                use.terminal_reasoning = reasoning
            # Another external code needs a dispatched resend; fetching one automatically would repeat the entry.
            return skipped("external_code_not_retried")
        if skyvern_context.multi_field_totp_retry_budget_exhausted(task.task_id):
            assert previous_rejection is not None
            if previous_rejection.submitted_at is None:
                return skipped("retry_budget_exhausted")
        else:
            if attempt is None:
                return skipped("no_attempt")
            if attempt.filled_code_hash is None or attempt.filled_at is None or attempt.filled_url is None:
                return skipped("no_delivery")
            if page is None:
                return skipped("no_page")
            if scraped_page is None:
                return skipped("no_snapshot")
        failure_reason = "rejection_binding_failed"
        try:
            binding = None
            if previous_rejection is None or not previous_rejection.retry_used:
                assert attempt is not None and page is not None and scraped_page is not None
                if page.url != attempt.filled_url:
                    return skipped("url_changed")
                if attempt.filled_loader_id is not None and (
                    await get_main_document_loader_id(page) != attempt.filled_loader_id
                ):
                    return skipped("loader_changed")
                if speculative_task is not None and not await cancel_and_wait(
                    speculative_task,
                    speculative_deadline,
                    "Speculative next-step plan did not stop in time for the TOTP retry",
                    step_id=step.step_id,
                ):
                    # Refilling the boxes while the plan may still be scraping the page would race it.
                    return skipped("speculative_plan_still_running")
                delivered_identity = attempt.filled_group_identity or multi_field_totp_group_identity(
                    scraped_page, attempt.expected_digits
                )
                fresh = await scraped_page.generate_scraped_page_without_screenshots()
                ids = _multi_field_totp_box_group(fresh, attempt.expected_digits)
                if not ids:
                    return skipped("group_not_found")
                if delivered_identity is None:
                    return skipped("group_identity_unavailable")
                if multi_field_totp_group_identity(fresh, attempt.expected_digits) != delivered_identity:
                    return skipped("group_identity_changed")
                rebound_attempt = replace(attempt, box_element_ids=ids)
                binding = await _refresh_multi_field_totp_group_binding(
                    fresh, page, rebound_attempt, fresh_snapshot=fresh, **log_context
                )
                if isinstance(binding, MultiFieldTotpBindingFailure):
                    return skipped(f"binding_{binding.value}")
                attempt.box_element_ids = binding[1]
            failure_reason = "rejection_prompt_failed"
            prompt_rejection = previous_rejection
            if prompt_rejection is None and attempt is not None and attempt.filled_code_hash:
                prompt_rejection = MultiFieldTotpRejection(
                    attempt.filled_code_hash,
                    naive_utc_now(),
                    attempt.valid_from,
                    "",
                    expected_digits=attempt.expected_digits,
                    hint_code=attempt.hint_code,
                )
            prompt_fields = _replace_multi_field_totp_prompt_code(
                task.task_id,
                dict(
                    reasoning=reasoning,
                    intention=intention,
                    response=response,
                    failure_categories=json.dumps(failure_categories or []),
                    navigation_goal=task.navigation_goal,
                    terminate_criterion=task.terminate_criterion,
                    complete_criterion=task.complete_criterion,
                    matched_error_reasoning=[
                        *matched_error_reasoning,
                        *((error.reasoning for error in (step.output.errors or [])) if step.output else ()),
                    ],
                ),
                rejection=prompt_rejection,
            )
            for field_name in ("reasoning", "intention", "response"):
                prompt_fields[field_name] = _mask_multi_field_totp_rejection_digits(prompt_fields[field_name])
            prompt_fields["matched_error_reasoning"] = [
                _mask_multi_field_totp_rejection_digits(item) for item in prompt_fields["matched_error_reasoning"]
            ]
            safe_reason = prompt_fields["reasoning"]
            prompt = prompt_engine.load_prompt(
                "multi-field-totp-rejection-check",
                retry_already_submitted=bool(
                    previous_rejection and previous_rejection.retry_used and previous_rejection.submitted_at
                ),
                **prompt_fields,
            )
            llm_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(
                task.llm_key, default=get_org_aware_primary_llm_api_handler()
            )
            classifier_error_type = None
            try:
                classification_response = await asyncio.wait_for(
                    llm_handler(
                        prompt=prompt, step=step, screenshots=[], prompt_name="multi-field-totp-rejection-check"
                    ),
                    timeout=30,
                )
                code_rejected = parse_multi_field_totp_rejection(classification_response)
            except Exception as exc:
                code_rejected = False
                classifier_error_type = type(exc).__name__
            LOG.info(
                "Multi-field TOTP rejection check",
                code_rejected=code_rejected,
                source=source,
                error_type=classifier_error_type,
                **log_context,
            )
            if not code_rejected:
                return skipped("classifier_error" if classifier_error_type else "classifier_no")
            if previous_rejection is not None and previous_rejection.retry_used:
                LOG.info("Multi-field TOTP rejected twice", **log_context)
                return RetryOutcome.SECOND_REJECTION
            if skyvern_context.multi_field_totp_retry_budget_exhausted(task.task_id):
                return skipped("retry_budget_exhausted")
            assert attempt is not None and page is not None and scraped_page is not None
            assert attempt.filled_code_hash is not None
            assert attempt.filled_at is not None
            if binding is None or isinstance(binding, MultiFieldTotpBindingFailure):
                return skipped("binding_unconfirmed")
            failure_reason = "rejection_binding_failed"
            binding = await _refresh_multi_field_totp_group_binding(binding[0], page, attempt, **log_context)
            if isinstance(binding, MultiFieldTotpBindingFailure):
                return skipped(f"binding_{binding.value}")
            if page.url != attempt.filled_url:
                return skipped("url_changed")
            if (
                attempt.filled_loader_id is not None
                and await get_main_document_loader_id(page) != attempt.filled_loader_id
            ):
                return skipped("loader_changed")
            failure_reason = "retry_state_failed"
            rejection = MultiFieldTotpRejection(
                rejected_code_hash=attempt.filled_code_hash,
                rejected_at=naive_utc_now(),
                rejected_valid_from=attempt.valid_from,
                original_reason=safe_reason,
                expected_digits=attempt.expected_digits,
                hint_code=attempt.hint_code,
                rejected_code_obtained_at=datetime.fromtimestamp(
                    min(attempt.external_code_obtained_at, attempt.filled_at)
                    if attempt.external_code_obtained_at is not None
                    else attempt.filled_at,
                    UTC,
                ).replace(tzinfo=None)
                if attempt.code_source == "external"
                else None,
            )
            attempt.box_element_ids = binding[1]
            context.multi_field_totp_rejections[task.task_id] = rejection
            context.reset_attempt(task.task_id)
            context.pop_totp_code(task.task_id)
            try:
                LOG.info("Multi-field TOTP rejection detected, retrying once", **log_context)
                if attempt.code_source == "external":
                    if not (task.totp_verification_url or task.totp_identifier):
                        return unable_to_resubmit("external_source_unavailable")
                    failure_reason = "external_code_poll_failed"
                    workflow_run = (
                        await app.DATABASE.workflow_runs.get_workflow_run(task.workflow_run_id)
                        if task.workflow_run_id
                        else None
                    )
                    otp_value = await poll_otp_value(
                        organization_id=task.organization_id,
                        task_id=task.task_id,
                        workflow_run_id=task.workflow_run_id,
                        workflow_id=workflow_run.workflow_id if workflow_run else None,
                        workflow_permanent_id=workflow_run.workflow_permanent_id if workflow_run else None,
                        otp_request_id=task.otp_request_id,
                        totp_verification_url=task.totp_verification_url,
                        totp_identifier=task.totp_identifier,
                        expected_otp_type=OTPType.TOTP,
                        multi_field_expected_digits=attempt.expected_digits,
                        created_after=rejection.rejected_code_obtained_at,
                        rejected_code_hash=rejection.rejected_code_hash,
                    )
                    if otp_value is None or otp_value.from_credential_seed:
                        return unable_to_resubmit("fresh_external_code_unavailable")
                    external_code = normalize_multi_field_totp_code(
                        otp_value.value, attempt.expected_digits, task_id=task.task_id
                    )
                    if external_code is None:
                        return unable_to_resubmit("unsupported_code_format")
                    context.register_secret_value(external_code)
                    context.totp_codes[f"{task.task_id}_totp_cache"] = external_code
                    attempt.external_code_obtained_at = time.time()
                failure_reason = "fresh_code_resolution_failed"
                code = await _resolve_multi_field_totp_code(task, attempt)
                if isinstance(code, ActionFailure):
                    return unable_to_resubmit("fresh_code_unavailable")
                context.register_secret_value(code)
                if hashlib.sha256(code.encode()).hexdigest() == rejection.rejected_code_hash:
                    return unable_to_resubmit("fresh_code_rejected")
                # Resolution can wait for a new window or an external push; bind again before writing.
                failure_reason = "retry_binding_failed"
                binding = await _refresh_multi_field_totp_group_binding(binding[0], page, attempt, **log_context)
                if isinstance(binding, MultiFieldTotpBindingFailure):
                    return unable_to_resubmit("binding_unconfirmed")
                fresh, ids = binding
                attempt.box_element_ids = ids
                failure_reason = "clear_failed"
                if not await asyncio.wait_for(clear_multi_field_totp_boxes(page, fresh, ids), timeout=15):
                    return unable_to_resubmit("clear_failed")
                pre_fill_attempt = replace(attempt, box_element_ids=ids.copy())
                failure_reason = "fill_failed"
                result = await _fill_multi_field_totp_group(page, fresh, task, attempt, code)
                if not isinstance(result, ActionSuccess):
                    return unable_to_resubmit("fill_failed")
                rejection.delivered_code_hashes.add(
                    attempt.filled_code_hash or hashlib.sha256(code.encode()).hexdigest()
                )
                failure_reason = "post_fill_binding_failed"
                if isinstance(result.data, dict) and result.data.get("totp_submission_observed"):
                    submitted = True
                elif isinstance(
                    binding := await _refresh_multi_field_totp_group_binding(
                        fresh, page, pre_fill_attempt, **log_context
                    ),
                    MultiFieldTotpBindingFailure,
                ):
                    submitted = (
                        binding == MultiFieldTotpBindingFailure.TEARDOWN
                        and attempt.observed_max_filled == attempt.expected_digits
                    )
                else:
                    fresh, ids = binding
                    attempt.box_element_ids = ids
                    failure_reason = "submission_failed"
                    submitted = await asyncio.wait_for(
                        submit_multi_field_totp_retry(page, fresh, attempt, binding_confirmed=True, **log_context),
                        timeout=15,
                    )
                if not submitted:
                    return unable_to_resubmit("no_submission_evidence")
                rejection.retry_used = True
                rejection.submitted_at = naive_utc_now()
                LOG.info("Multi-field TOTP retry submitted", **log_context)
                return RetryOutcome.RETRIED
            finally:
                if not rejection.retry_used:
                    if previous_rejection is None:
                        context.multi_field_totp_rejections.pop(task.task_id, None)
                    else:
                        context.multi_field_totp_rejections[task.task_id] = previous_rejection
        except Exception as exc:
            if isinstance(exc, MultiFieldTotpSubmitControlNotActionable):
                return unable_to_resubmit(
                    "submit_control_not_actionable",
                    error=exc.__cause__ if isinstance(exc.__cause__, Exception) else exc,
                )
            return unable_to_resubmit(failure_reason, error=exc)

    async def _handle_completed_step_with_parallel_verification(
        self,
        organization: Organization,
        task: Task,
        step: Step,
        page: Page | None,
        browser_state: BrowserState,
        scraped_page: ScrapedPage,
        engine: RunEngine,
        task_block: BaseTaskBlock | None = None,
    ) -> tuple[bool | None, Step | None, Step | None]:
        """
        Handle completed step with parallel verification optimization.

        Runs two tasks in parallel:
        1. Verify if user goal is complete (check-user-goal)
        2. Pre-scrape page for next step

        If goal is complete, cancel pre-scraping and mark task done.
        If goal not complete, use pre-scraped data for next step execution.

        Note: This should only be called when verification is needed (i.e., when
        the standard flow would have called check_user_goal_complete in agent_step).
        """
        parallel_deadline = asyncio.get_running_loop().time() + PARALLEL_VERIFICATION_TIMEOUT_SECONDS
        verification_task = asyncio.create_task(
            self.check_user_goal_complete(
                page=page,
                scraped_page=scraped_page,
                task=task,
                step=step,
                verification_trigger="periodic_after_step",
            ),
            name=f"verify_goal_{step.step_id}",
        )

        next_step = await app.DATABASE.tasks.create_step(
            task_id=task.task_id,
            order=step.order + 1,
            retry_index=0,
            organization_id=task.organization_id,
        )

        speculative_task: asyncio.Task[SpeculativePlan | None] = asyncio.create_task(
            self._speculate_next_step_plan(
                organization=organization,
                task=task,
                current_step=step,
                next_step=next_step,
                browser_state=browser_state,
                engine=engine,
            ),
            name=f"speculate_next_step_{step.step_id}",
        )

        try:
            complete_action = await wait_for_task(
                verification_task,
                parallel_deadline,
                "Parallel goal verification did not finish in time, cancelling it",
                step_id=step.step_id,
            )
        except CancelledError:
            abandon_task(speculative_task)
            raise
        except TaskWaitExpired:
            complete_action = None
        except Exception:
            LOG.warning(
                "User goal verification failed in parallel mode, will continue with next step",
                step_id=step.step_id,
                exc_info=True,
            )
            complete_action = None

        if isinstance(complete_action, CompleteAction):
            try:
                gate_accepts = await app.AGENT_FUNCTION.gate_step_completion(
                    task=task,
                    step=step,
                    task_block=task_block,
                    page=page,
                    browser_state=browser_state,
                )
            except CompletionGateTerminationError:
                self._schedule_discarded_plan_persist(next_step, speculative_task)
                raise
            if not gate_accepts:
                LOG.info(
                    "Step completion vetoed by completion gate; continuing with next step",
                    task_id=task.task_id,
                    step_id=step.step_id,
                )
                complete_action = None

        retry_outcome = RetryOutcome.NO_RETRY
        if isinstance(complete_action, TerminateAction):
            retry_outcome = await self._maybe_retry_multi_field_totp_after_rejection(
                task,
                step,
                page,
                scraped_page,
                complete_action.reasoning,
                complete_action.failure_categories,
                speculative_task,
                speculative_deadline=parallel_deadline,
                source="periodic",
                intention=complete_action.intention,
                response=complete_action.response,
                matched_error_reasoning=[error.reasoning for error in (complete_action.errors or [])],
            )
            if retry_outcome == RetryOutcome.RETRIED:
                # A retry only happens once the speculative plan has ended, so this does not wait on it.
                await self._persist_speculative_metadata_for_discarded_plan(next_step, speculative_task)
                complete_action = None

        if complete_action is not None:
            self._schedule_discarded_plan_persist(next_step, speculative_task)

            working_page = (
                page
                if page is not None or isinstance(browser_state, SurfaceBrowserState)
                else await browser_state.must_get_working_page()
            )

            if step.output is None:
                step.output = AgentStepOutput(action_results=[], actions_and_results=[], errors=[])
            if step.output.action_results is None:
                step.output.action_results = []
            if step.output.actions_and_results is None:
                step.output.actions_and_results = []

            persisted_action = cast(Action, complete_action)
            if isinstance(persisted_action, (CompleteAction, TerminateAction)):
                persisted_action.organization_id = task.organization_id
                persisted_action.workflow_run_id = task.workflow_run_id
                persisted_action.task_id = task.task_id
                persisted_action.step_id = step.step_id
                persisted_action.step_order = step.order
                persisted_action.action_order = len(step.output.actions_and_results)

            action_results = await ActionHandler.handle_action(
                scraped_page,
                task,
                step,
                working_page,  # type: ignore[arg-type]
                persisted_action,
            )
            await self.record_artifacts_after_action(task, step, browser_state, engine, persisted_action)
            step.output.action_results.extend(action_results)
            step.output.actions_and_results.append((persisted_action, action_results))
            if isinstance(persisted_action, DecisiveAction) and persisted_action.errors:
                step.output.errors.extend(persisted_action.errors)
                step.output.terminal_user_errors = True
            # On a frame no hosted page backs, a refused completion check is the only proof there is, so it stands.
            completion_refused = (
                isinstance(persisted_action, CompleteAction)
                and not scraped_page.browser_backed
                and not all(result.success for result in action_results)
            )
            if completion_refused:
                LOG.info(
                    "Parallel verification: completion refused on a non-browser surface",
                    step_id=step.step_id,
                    task_id=task.task_id,
                )

            if isinstance(persisted_action, TerminateAction):
                LOG.warning(
                    "Parallel verification: termination required, marking task as terminated",
                    step_id=step.step_id,
                    task_id=task.task_id,
                    reasoning_type=type(complete_action.reasoning).__name__,
                    reasoning_length=(
                        len(complete_action.reasoning) if isinstance(complete_action.reasoning, str) else None
                    ),
                )
                final_status = step.speculative_original_status or StepStatus.completed
                step.speculative_original_status = None
                step.status = final_status
                last_step = await self.update_step(
                    step,
                    status=final_status,
                    output=step.output,
                    is_last=True,
                )
                task_errors = None
                if persisted_action.errors:
                    task_errors = [error.model_dump() for error in persisted_action.errors]
                failure_reason = (
                    SECOND_REJECTION_REASON
                    if retry_outcome == RetryOutcome.SECOND_REJECTION
                    else persisted_action.reasoning
                )
                if persisted_action.errors:
                    failure_reason = "; ".join(error.reasoning for error in persisted_action.errors)
                failure_category = bounded_failure_categories(persisted_action.failure_categories) or (
                    app.AGENT_FUNCTION.classify_failure(failure_reason, status=TaskStatus.terminated)
                )
                LOG.info(
                    "Task failure classified",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    organization_id=task.organization_id,
                    task_status="terminated",
                    failure_category=failure_category,
                    primary_failure_category=failure_category[0].get("category") if failure_category else None,
                    failure_category_source="llm" if persisted_action.failure_categories else "code_level",
                    failure_category_path="terminate_check_goal",
                )
                await self.update_task(
                    task,
                    status=TaskStatus.terminated,
                    failure_reason=failure_reason,
                    errors=task_errors,
                    failure_category=failure_category,
                )
                return True, last_step, None

            if not completion_refused:
                if isinstance(persisted_action, CompleteAction) and task.navigation_goal and task.data_extraction_goal:
                    task = await self._run_data_extraction_after_complete_action(
                        task=task,
                        step=step,
                        scraped_page=scraped_page,
                        working_page=working_page,
                    )

                LOG.info(
                    "Parallel verification: goal achieved, marking task as completed",
                    step_id=step.step_id,
                    task_id=task.task_id,
                )
                final_status = step.speculative_original_status or StepStatus.completed
                step.speculative_original_status = None
                step.status = final_status
                last_step = await self.update_step(
                    step,
                    status=final_status,
                    output=step.output,
                    is_last=True,
                )
                extracted_information = await self.get_extracted_information_for_task(task)
                await app.AGENT_FUNCTION.settle_page_reload_signal(task=task, raise_signal=False, accept=True)
                await self.update_task(
                    task,
                    status=TaskStatus.completed,
                    extracted_information=extracted_information,
                )
                return True, last_step, None

        LOG.info(
            "Parallel verification: goal not achieved, awaiting speculative extract-actions",
            sampling=True,
            step_id=step.step_id,
            task_id=task.task_id,
        )

        # Budget check must precede speculative_task await so exhausted steps cancel early.
        context = skyvern_context.current()
        override_max_steps_per_run = context.max_steps_override if context else None
        max_steps_per_run = (
            override_max_steps_per_run
            or task.max_steps_per_run
            or organization.max_steps_per_run
            or settings.MAX_STEPS_PER_RUN
        )

        try:
            workflow_run_budget = await self._check_workflow_run_step_budget(organization, task)
        except Exception:
            LOG.warning("Budget preflight failed, cancelling speculative task", exc_info=True)
            await cancel_and_wait(
                speculative_task,
                parallel_deadline,
                "Speculative next-step plan did not stop in time after the budget preflight failed",
                step_id=step.step_id,
            )
            raise
        budget_exhausted = workflow_run_budget is not None and workflow_run_budget[0] >= workflow_run_budget[1]
        steps_exhausted = step.order + 1 >= max_steps_per_run

        if budget_exhausted or steps_exhausted:
            LOG.info(
                "Cancelled speculative task — budget or max-steps exhausted",
                step_id=step.step_id,
                budget_exhausted=budget_exhausted,
                steps_exhausted=steps_exhausted,
            )
            await cancel_and_wait(
                speculative_task,
                parallel_deadline,
                "Speculative next-step plan did not stop in time after the step budget ran out",
                step_id=step.step_id,
            )
            speculative_plan = None
        else:
            try:
                speculative_plan = (
                    None
                    if retry_outcome == RetryOutcome.RETRIED
                    else await wait_for_task(
                        speculative_task,
                        parallel_deadline,
                        "Speculative next-step plan did not finish in time, cancelling it",
                        step_id=step.step_id,
                    )
                )
            except CancelledError:
                # Only the speculative task's own cancellation is absorbed; the step's must reach the run timeout.
                if cancellation_pending():
                    raise
                LOG.debug("Speculative extract-actions cancelled after verification finished", step_id=step.step_id)
                speculative_plan = None
            except TaskWaitExpired:
                speculative_plan = None
            except Exception:
                LOG.warning(
                    "Speculative extract-actions failed, next step will run sequentially",
                    step_id=step.step_id,
                    exc_info=True,
                )
                speculative_plan = None

        if budget_exhausted and workflow_run_budget is not None:
            last_step = await self._terminate_for_workflow_run_step_budget(
                organization=organization,
                task=task,
                step=step,
                total_workflow_run_steps=workflow_run_budget[0],
                max_steps_per_workflow_run=workflow_run_budget[1],
                speculative_next_step=next_step,
            )
            return False, last_step, None

        if steps_exhausted:
            LOG.info(
                "Step completed but max steps reached, marking task as failed",
                step_order=step.order,
                step_retry=step.retry_index,
                max_steps=max_steps_per_run,
            )
            final_status = step.speculative_original_status or StepStatus.completed
            step.speculative_original_status = None
            step.status = final_status
            last_step = await self.update_step(
                step,
                status=final_status,
                output=step.output,
                is_last=True,
            )

            generated_failure_reason = await self.summary_failure_reason_for_max_steps(
                organization=organization,
                task=task,
                step=step,
                page=page,
                engine_selection=browser_state.engine_selection,
            )
            failure_reason = f"Reached the maximum steps ({max_steps_per_run}). Possible failure reasons: {generated_failure_reason.reasoning}"
            errors = [ReachMaxStepsError().model_dump()] + [
                error.model_dump() for error in generated_failure_reason.errors
            ]
            failure_category = generated_failure_reason.failure_categories or app.AGENT_FUNCTION.classify_failure(
                failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
            )
            LOG.info(
                "Task failure classified",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                organization_id=task.organization_id,
                task_status="failed",
                failure_category=failure_category,
                primary_failure_category=failure_category[0].get("category") if failure_category else None,
                failure_category_source="llm" if generated_failure_reason.failure_categories else "code_level",
                failure_category_path="max_steps",
            )

            await self._cancel_speculative_step(next_step)

            await self.update_task(
                task,
                status=TaskStatus.failed,
                failure_reason=failure_reason,
                errors=errors,
                failure_category=failure_category,
            )
            return False, last_step, None

        if speculative_plan:
            context = skyvern_context.ensure_context()
            context.speculative_plans[next_step.step_id] = speculative_plan
            LOG.info(
                "Stored speculative extract-actions plan for next step",
                current_step_id=step.step_id,
                next_step_id=next_step.step_id,
            )

        step.status = step.speculative_original_status or StepStatus.completed
        step.speculative_original_status = None

        return None, None, next_step

    @staticmethod
    async def _stopped_computer_surface(task: Task) -> ComputerSurfaceError | None:
        # A browser task on a bound run uses the machine's browser, which a stopped surface does not stop.
        # A fenced lease also voids the machine's browser, so an unknown engine stops rather than retries.
        if not _is_computer_use_task(task, when_unknown=True):
            return None
        try:
            surface = await app.AGENT_FUNCTION.get_computer_surface(task)
        except Exception as error:
            # A failed lookup falls through to the ordinary retry path.
            LOG.debug("Computer surface lookup failed", error_type=type(error).__name__)
            return None
        return surface.stopped if surface is not None else None

    async def handle_failed_step(self, organization: Organization, task: Task, step: Step) -> Step | None:
        if (stopped := await self._stopped_computer_surface(task)) is not None:
            # The surface sends nothing more, so a retry could only fail the same way.
            failure_reason = stopped.failure_reason
            LOG.warning("Computer surface stopped the run, marking task as failed without retry", code=stopped.code)
            await self.update_task(
                task,
                TaskStatus.failed,
                failure_reason=failure_reason,
                failure_category=app.AGENT_FUNCTION.classify_failure(
                    failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
                ),
            )
            return None
        max_retries_per_step = (
            organization.max_retries_per_step
            # we need to check by None because 0 is a valid value for max_retries_per_step
            if organization.max_retries_per_step is not None
            else settings.MAX_RETRIES_PER_STEP
        )
        step_errors = (
            step.output.errors if step.output and step.output.errors and step.output.terminal_user_errors else []
        )
        if step_errors:
            failure_reason = "; ".join(error.reasoning for error in step_errors)
            failure_category = app.AGENT_FUNCTION.classify_failure(
                failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
            )
            existing_errors = {
                (error.get("error_code"), error.get("reasoning"))
                for error in (task.errors or [])
                if isinstance(error, dict)
            }
            new_step_errors = [
                error.model_dump()
                for error in step_errors
                if (error.error_code, error.reasoning) not in existing_errors
            ]
            LOG.warning(
                "Step failed with user-defined errors, marking task as failed without retry",
                task_id=task.task_id,
                step_id=step.step_id,
                step_order=step.order,
                step_retry=step.retry_index,
                error_codes=[error.error_code for error in step_errors],
            )
            await self.update_task(
                task,
                TaskStatus.failed,
                failure_reason=failure_reason,
                errors=new_step_errors,
                failure_category=failure_category,
            )
            return None

        if (download_failure := _session_download_failure(step)) is not None:
            # A retry would click again: this file passes the same limit, and one still arriving gets a second copy.
            LOG.warning("Browser session refused or did not finish a download, marking task as failed without retry")
            await self.update_task(
                task,
                TaskStatus.failed,
                failure_reason=download_failure,
                failure_category=app.AGENT_FUNCTION.classify_failure(
                    download_failure, fallback_to_unknown=True, status=TaskStatus.failed
                ),
            )
            return None

        if step.retry_index >= max_retries_per_step:
            LOG.warning(
                "Step failed after max retries, marking task as failed",
                step_order=step.order,
                step_retry=step.retry_index,
                max_retries=settings.MAX_RETRIES_PER_STEP,
            )
            browser_state = app.BROWSER_MANAGER.get_for_task(task_id=task.task_id, workflow_run_id=task.workflow_run_id)
            page = None
            if browser_state is not None:
                page = await browser_state.get_working_page()

            failure_response = await self.summary_failure_reason_for_max_retries(
                organization=organization,
                task=task,
                step=step,
                page=page,
                max_retries=max_retries_per_step,
                engine_selection=browser_state.engine_selection if browser_state is not None else None,
            )

            user_errors = list(failure_response.errors)
            # Preserve mapped error recovery without treating taxonomy case variants as customer codes.
            for category_name in failure_response._rejected_failure_categories:
                if category_name.upper() in FailureCategory.__members__:
                    continue
                error_code = resolve_error_code_mapping_key(category_name, task.error_code_mapping)
                if error_code and error_code not in {error.error_code for error in user_errors}:
                    user_errors.append(
                        UserDefinedError(
                            error_code=error_code,
                            # Not the category's model-written reasoning, which can echo a secret from the run.
                            reasoning=f"{error_code}: {(task.error_code_mapping or {})[error_code]}",
                            confidence_float=1.0,
                        )
                    )
            # A mapped code means the page told us why the task cannot proceed: that is a termination
            # with the customer's code, not a retry-budget failure.
            task_status = TaskStatus.terminated if user_errors else TaskStatus.failed
            retry_limit_reason = f"Max retries per step ({max_retries_per_step}) exceeded."
            retry_advice = "Review the last failed action before retrying."
            # Only pass new errors — update_task() appends to existing errors in the DB
            new_errors: list[dict[str, Any]] = [error.model_dump() for error in user_errors] or [
                ReachMaxRetriesError(reasoning=f"{retry_limit_reason} {retry_advice}").model_dump()
            ]
            if user_errors:
                LOG.info(
                    "Detected user-defined errors for max retries failure, marking task as terminated",
                    task_id=task.task_id,
                    error_codes=[e.error_code for e in user_errors],
                )

            summary_reasoning = (failure_response.reasoning or "").strip()
            if summary_reasoning:
                failure_reason = f"{retry_limit_reason} Possible failure reasons: {summary_reasoning}"
            else:
                failure_reason = f"{retry_limit_reason} {retry_advice}"
            failure_category = failure_response.failure_categories or app.AGENT_FUNCTION.classify_failure(
                failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
            )
            LOG.info(
                "Task failure classified",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                organization_id=task.organization_id,
                task_status=task_status.value,
                failure_category=failure_category,
                primary_failure_category=failure_category[0].get("category") if failure_category else None,
                failure_category_source=(
                    failure_response.failure_category_source
                    or ("llm" if failure_response.failure_categories else "code_level")
                ),
                failure_category_path="max_retries",
            )
            await self.update_task(
                task,
                task_status,
                failure_reason=failure_reason,
                errors=new_errors,
                failure_category=failure_category,
            )
            return None
        else:
            LOG.warning(
                "Step failed, retrying",
                step_order=step.order,
                step_retry=step.retry_index,
            )
            next_step = await app.DATABASE.tasks.create_step(
                task_id=task.task_id,
                organization_id=task.organization_id,
                order=step.order,
                retry_index=step.retry_index + 1,
            )
            return next_step

    def _filter_response_errors(self, task: Task, step: Step, errors: list[UserDefinedError]) -> list[UserDefinedError]:
        canonical = [
            error.model_copy(update={"error_code": key})
            if (key := resolve_error_code_mapping_key(error.error_code, task.error_code_mapping))
            else error
            for error in errors
        ]
        kept, dropped = filter_to_user_defined_codes(canonical, task.error_code_mapping)
        if dropped:
            LOG.warning(
                "Dropped LLM-returned error codes not in user error_code_mapping",
                task_id=task.task_id,
                step_id=step.step_id,
                dropped_count=len(dropped),
                allowed_codes_count=len(task.error_code_mapping or {}),
            )
        return kept

    async def summary_failure_reason_for_max_steps(
        self,
        organization: Organization,
        task: Task,
        step: Step,
        page: Page | None,
        engine_selection: BrowserEngineSelection | None,
    ) -> MaxStepsReasonResponse:
        steps_results = []
        llm_errors: list[str] = []

        try:
            steps = await app.DATABASE.tasks.get_task_steps(
                task_id=task.task_id, organization_id=organization.organization_id
            )
            for step_cnt, cur_step in enumerate(steps):
                if cur_step.output is None:
                    continue

                if len(cur_step.output.errors) > 0:
                    failure_reason = ";".join([repr(err) for err in cur_step.output.errors])
                    return MaxStepsReasonResponse(
                        page_info="",
                        reasoning=failure_reason,
                        errors=cur_step.output.errors,
                    )

                if cur_step.output.actions_and_results is None:
                    continue

                action_result_summary: list[str] = []
                step_result: dict[str, Any] = {
                    "order": step_cnt,
                }
                for action, action_results in cur_step.output.actions_and_results:
                    if len(action_results) == 0:
                        continue
                    last_result = action_results[-1]

                    # Check if this is an LLM provider error
                    if not last_result.success:
                        exception_type = last_result.exception_type or ""
                        exception_message = last_result.exception_message or ""
                        if (
                            exception_type in (LLM_PROVIDER_ERROR_TYPE, LLM_PROVIDER_ERROR_RETRYABLE_TASK_TYPE)
                            or "LLMProvider" in exception_message
                        ):
                            llm_errors.append(f"Step {step_cnt}: {exception_message}")

                    action_result_summary.append(
                        f"{action.reasoning}(action_type={action.action_type}, result={'success' if last_result.success else 'failed'})"
                    )
                step_result["actions_result"] = action_result_summary
                steps_results.append(step_result)

            # If we detected LLM errors, return a clear message without calling the LLM
            if llm_errors:
                llm_error_details = "; ".join(llm_errors)
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed due to LLM service errors. The LLM provider encountered errors and was unable to process the requests. "
                        f"This is typically caused by rate limiting, service outages, or resource exhaustion from the LLM provider. "
                        f"Error details: {llm_error_details}"
                    ),
                    errors=[],
                )

            scroll = True
            if await service_utils.is_cua_task(task=task):
                scroll = False

            screenshots: list[bytes] = []
            if page is not None:
                screenshots = await SkyvernFrame.take_split_screenshots(
                    page=page,
                    url=page.url,
                    scroll=scroll,
                    engine_selection=engine_selection,
                )

            prompt = prompt_engine.load_prompt(
                "summarize-max-steps-reason",
                step_count=len(steps),
                navigation_goal=task.navigation_goal,
                navigation_payload=task.navigation_payload,
                steps=steps_results,
                error_code_mapping_str=(json.dumps(task.error_code_mapping) if task.error_code_mapping else None),
                antibot_evidence_str=prompt_evidence_str(task) if task.error_code_mapping else None,
                local_datetime=datetime.now(skyvern_context.ensure_context().tz_info).isoformat(),
            )
            json_response = await get_org_aware_primary_llm_api_handler(default=app.LLM_API_HANDLER)(
                prompt=prompt,
                screenshots=screenshots,
                step=step,
                prompt_name="summarize-max-steps-reason",
                system_prompt=task.workflow_system_prompt,
            )
            response = MaxStepsReasonResponse.model_validate(json_response)
            _append_mapped_category_errors(
                response.errors,
                response.failure_categories,
                task.error_code_mapping,
                response._rejected_failure_categories,
            )
            response.errors = self._filter_response_errors(task=task, step=step, errors=response.errors)
            return response
        except Exception:
            LOG.warning("Failed to summary the failure reason")
            # Check if we have LLM errors even if the summarization failed
            if llm_errors:
                llm_error_details = "; ".join(llm_errors)
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed due to LLM service errors. The LLM provider encountered errors and was unable to process the requests. "
                        f"Error details: {llm_error_details}"
                    ),
                    errors=[],
                )
            if steps_results:
                last_step_result = steps_results[-1]
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=f"Step {last_step_result['order']}: {last_step_result['actions_result']}",
                    errors=[],
                )
            return MaxStepsReasonResponse(
                page_info="",
                reasoning="",
                errors=[],
            )

    async def summary_failure_reason_for_max_retries(
        self,
        organization: Organization,
        task: Task,
        step: Step,
        page: Page | None,
        max_retries: int,
        engine_selection: BrowserEngineSelection | None,
    ) -> MaxStepsReasonResponse:
        html = ""
        screenshots: list[bytes] = []
        steps_results = []
        llm_errors: list[str] = []
        steps_without_actions = 0

        try:
            steps = await app.DATABASE.tasks.get_task_steps(
                task_id=task.task_id, organization_id=organization.organization_id
            )

            # Check for LLM provider errors in the failed steps
            for step_cnt, cur_step in enumerate(steps[-max_retries:]):
                if cur_step.status == StepStatus.failed:
                    # Count steps that failed without producing actions due to LLM issues:
                    # - No output at all (catastrophic failure before any result persisted)
                    # - Output exists but no actions AND step_exception confirms an
                    #   LLM-specific failure (e.g. context window exceeded)
                    if not cur_step.output or (
                        not cur_step.output.actions_and_results
                        and cur_step.output.step_exception in _LLM_STEP_EXCEPTIONS
                    ):
                        steps_without_actions += 1

                if cur_step.output and cur_step.output.actions_and_results:
                    action_result_summary: list[str] = []
                    step_result: dict[str, Any] = {
                        "order": step_cnt,
                    }
                    for action, action_results in cur_step.output.actions_and_results:
                        if len(action_results) == 0:
                            continue
                        last_result = action_results[-1]
                        if last_result.success:
                            continue
                        reason = last_result.exception_message or ""

                        # Check if this is an LLM provider error
                        exception_type = last_result.exception_type or ""
                        if (
                            exception_type in (LLM_PROVIDER_ERROR_TYPE, LLM_PROVIDER_ERROR_RETRYABLE_TASK_TYPE)
                            or "LLMProvider" in reason
                        ):
                            llm_errors.append(f"Step {step_cnt}: {reason}")

                        action_result_summary.append(
                            f"{action.reasoning}(action_type={action.action_type}, result=failed, reason={reason})"
                        )
                    step_result["actions_result"] = action_result_summary
                    steps_results.append(step_result)

            # If we detected LLM errors, return a clear message without calling the LLM
            if llm_errors:
                llm_error_details = "; ".join(llm_errors)
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed due to LLM service errors. The LLM provider encountered errors and was unable to process the requests. "
                        f"This is typically caused by rate limiting, service outages, or resource exhaustion from the LLM provider. "
                        f"Error details: {llm_error_details}"
                    ),
                    errors=[],
                    failure_categories=_llm_error_category(
                        f"LLM provider errors detected across retry steps: {llm_error_details}"
                    ),
                    failure_category_source="code_level",
                )

            # If multiple steps failed without producing any actions, it's likely an LLM error during action extraction
            if steps_without_actions >= max_retries:
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed because all {max_retries} retry attempts failed to generate actions. "
                        f"This is typically caused by the page content exceeding the LLM context window, "
                        f"LLM service errors during action extraction (rate limiting, service outages), "
                        f"a malformed model response that could not be parsed into actions, "
                        f"or oversized input data. If the input is large, try reducing the page content or input data size."
                    ),
                    errors=[],
                    failure_categories=_llm_error_category(
                        "All retry steps failed without producing actions — "
                        "LLM context window exceeded, malformed response, or provider error during action extraction."
                    ),
                    failure_category_source="code_level",
                )

            if page is not None:
                skyvern_frame = await SkyvernFrame.create_instance(frame=page, engine_selection=engine_selection)
                html = truncate_page_html_for_summary(await skyvern_frame.get_content())
                # scroll=False: one current-viewport shot (the failing region) is enough for a
                # failure summary; avoids 10 full-page strips. SKY-10626.
                screenshots = await SkyvernFrame.take_split_screenshots(
                    page=page,
                    url=page.url,
                    scroll=False,
                    engine_selection=engine_selection,
                )

            prompt = prompt_engine.load_prompt(
                "summarize-max-retries-reason",
                navigation_goal=task.navigation_goal,
                navigation_payload=task.navigation_payload,
                steps=steps_results,
                page_html=html,
                max_retries=max_retries,
                error_code_mapping_str=(json.dumps(task.error_code_mapping) if task.error_code_mapping else None),
                antibot_evidence_str=prompt_evidence_str(task) if task.error_code_mapping else None,
                local_datetime=datetime.now(skyvern_context.ensure_context().tz_info).isoformat(),
            )
            json_response = await get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER)(
                prompt=prompt,
                screenshots=screenshots,
                step=step,
                prompt_name="summarize-max-retries-reason",
                system_prompt=task.workflow_system_prompt,
            )
            response = MaxStepsReasonResponse.model_validate(json_response)
            _append_mapped_category_errors(
                response.errors,
                response.failure_categories,
                task.error_code_mapping,
                response._rejected_failure_categories,
            )
            response.errors = self._filter_response_errors(task=task, step=step, errors=response.errors)
            return response
        except Exception:
            LOG.warning("Failed to summarize the failure reason for max retries")
            # Check if we have LLM errors even if the summarization failed
            if llm_errors:
                llm_error_details = "; ".join(llm_errors)
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed due to LLM service errors. The LLM provider encountered errors and was unable to process the requests. "
                        f"Error details: {llm_error_details}"
                    ),
                    errors=[],
                    failure_categories=_llm_error_category(
                        f"LLM provider errors detected across retry steps: {llm_error_details}"
                    ),
                    failure_category_source="code_level",
                )
            # If multiple steps failed without actions during summarization failure, still report it
            if steps_without_actions >= max_retries:
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=(
                        f"The task failed because all {max_retries} retry attempts failed to generate actions. "
                        f"This is typically caused by LLM service errors during action extraction."
                    ),
                    errors=[],
                    failure_categories=_llm_error_category(
                        "All retry steps failed without producing actions — "
                        "LLM context window exceeded or provider error during action extraction."
                    ),
                    failure_category_source="code_level",
                )
            if steps_results:
                last_step_result = steps_results[-1]
                return MaxStepsReasonResponse(
                    page_info="",
                    reasoning=f"Retry Step {last_step_result['order']}: {last_step_result['actions_result']}",
                    errors=[],
                )
            return MaxStepsReasonResponse(
                page_info="",
                reasoning="",
                errors=[],
            )

    async def _check_workflow_run_step_budget(
        self,
        organization: Organization,
        task: Task,
    ) -> tuple[int, int] | None:
        """Returns (total_steps_so_far, max_steps_per_workflow_run) when the org has a
        run-level cap and this task belongs to a workflow run; otherwise None.

        ``max_steps_per_workflow_run`` is a per-org cap on the step count summed across all
        task blocks of one attempt of a workflow run, so a retried run may spend up to
        cap x (max_retries + 1) steps under one run id. Distinct from the per-block
        ``max_steps_per_run`` ceiling.
        """
        if not task.workflow_run_id or not organization.max_steps_per_workflow_run:
            return None
        workflow_run_tasks = await app.DATABASE.tasks.get_tasks_by_workflow_run_id(
            task.workflow_run_id, attempt_number=task.attempt_number or 1
        )
        task_ids = [t.task_id for t in workflow_run_tasks]
        if not task_ids:
            return 0, organization.max_steps_per_workflow_run
        total_steps = await app.DATABASE.tasks.get_total_unique_progress_round_count_by_task_ids(
            task_ids=task_ids,
            organization_id=organization.organization_id,
        )
        return total_steps or 0, organization.max_steps_per_workflow_run

    async def _terminate_for_workflow_run_step_budget(
        self,
        *,
        organization: Organization,
        task: Task,
        step: Step,
        total_workflow_run_steps: int,
        max_steps_per_workflow_run: int,
        speculative_next_step: Step | None = None,
    ) -> Step:
        """Mark ``step`` as the last step of ``task`` and fail the task because the
        workflow run has hit its total-step budget. Returns the updated last step.

        ``speculative_next_step`` is the parallel-verification path's pre-created next
        step that must be cancelled when present.
        """
        LOG.info(
            "Step completed but workflow-run max steps reached, marking task as failed",
            step_order=step.order,
            step_retry=step.retry_index,
            workflow_run_id=task.workflow_run_id,
            total_workflow_run_steps=total_workflow_run_steps,
            max_steps_per_workflow_run=max_steps_per_workflow_run,
        )
        if speculative_next_step is not None:
            final_status = step.speculative_original_status or StepStatus.completed
            step.speculative_original_status = None
            step.status = final_status
            last_step = await self.update_step(
                step,
                status=final_status,
                output=step.output,
                is_last=True,
            )
        else:
            last_step = await self.update_step(step, is_last=True)

        failure_reason = (
            f"Workflow run reached the maximum total steps ({max_steps_per_workflow_run}) set on the organization."
        )
        errors = [ReachMaxStepsError().model_dump()]
        failure_category = app.AGENT_FUNCTION.classify_failure(
            failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
        )
        LOG.info(
            "Task failure classified",
            task_id=task.task_id,
            workflow_run_id=task.workflow_run_id,
            organization_id=task.organization_id,
            task_status="failed",
            failure_category=failure_category,
            primary_failure_category=failure_category[0].get("category") if failure_category else None,
            failure_category_source="code_level",
            failure_category_path="max_steps_per_workflow_run",
        )
        if speculative_next_step is not None:
            await self._cancel_speculative_step(speculative_next_step)
        await self.update_task(
            task,
            status=TaskStatus.failed,
            failure_reason=failure_reason,
            errors=errors,
            failure_category=failure_category,
        )
        return last_step

    async def handle_completed_step(
        self,
        organization: Organization,
        task: Task,
        step: Step,
        page: Page | None,
        task_block: BaseTaskBlock | None = None,
        browser_state: BrowserState | None = None,
        scraped_page: ScrapedPage | None = None,
        engine: RunEngine = RunEngine.skyvern_v1,
        complete_verification: bool = True,
    ) -> tuple[bool | None, Step | None, Step | None]:
        # A step whose only action was an internal-recovery close must not complete the block or trip
        # the max-steps failure by itself; the block's real action still runs on the next step. Read
        # once here so the parallel-verification path (which carries its own unconditional max-step
        # failure) is bypassed for recovery steps, not just the sequential path below.
        recovery_context = skyvern_context.current()
        recovery_only = recovery_context is not None and recovery_context.empty_page_recovery_step_id == step.step_id
        # Check if parallel verification should be used
        # Only use it when we have the required data AND when verification would normally happen
        task_completes_on_download = task_block and task_block.complete_on_download and task.workflow_run_id
        should_verify = (
            complete_verification
            and not step.is_goal_achieved(has_navigation_goal=bool(task.navigation_goal))
            and not step.is_terminated()
            and not isinstance(task_block, ActionBlock)
            and not task_completes_on_download
            and not recovery_only
            and (task.navigation_goal or task.complete_criterion)
        )

        if should_verify and browser_state and scraped_page:
            disable_user_goal_check = await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                "DISABLE_USER_GOAL_CHECK",
                task.workflow_run_id if task.workflow_run_id else task.task_id,
                properties={"task_url": task.url, "organization_id": task.organization_id},
            )

            if disable_user_goal_check:
                LOG.info(
                    "User goal verification disabled via feature flag",
                    step_id=step.step_id,
                    task_id=task.task_id,
                )
            else:
                return await self._handle_completed_step_with_parallel_verification(
                    organization=organization,
                    task=task,
                    step=step,
                    page=page,
                    browser_state=browser_state,
                    scraped_page=scraped_page,
                    engine=engine,
                    task_block=task_block,
                )

        goal_achieved = step.is_goal_achieved(has_navigation_goal=bool(task.navigation_goal))
        # A decisive COMPLETE action skips parallel verification, so this is the other place a
        # completion is accepted — gate it too, or the veto is bypassed whenever the agent emits
        # complete directly.
        if (
            goal_achieved
            and browser_state is not None
            and not await app.AGENT_FUNCTION.gate_step_completion(
                task=task,
                step=step,
                task_block=task_block,
                page=page,
                browser_state=browser_state,
            )
        ):
            LOG.info(
                "Decisive step completion vetoed by completion gate; continuing with next step",
                task_id=task.task_id,
                step_id=step.step_id,
            )
            goal_achieved = False
        if goal_achieved:
            LOG.info(
                "Step completed and goal achieved",
                step_order=step.order,
                step_retry=step.retry_index,
                **llm_response_log_metadata(step.output.model_dump() if step.output is not None else None),
            )
            last_step = await self.update_step(step, is_last=True)
            extracted_information = await self.get_extracted_information_for_task(task)
            await app.AGENT_FUNCTION.settle_page_reload_signal(task=task, raise_signal=False, accept=True)
            if task_completes_on_download:
                # Cleanup is the last chance to validate a native download before completion.
                task.extracted_information = extracted_information
            else:
                await self.update_task(
                    task,
                    status=TaskStatus.completed,
                    extracted_information=extracted_information,
                )
            return True, last_step, None
        if step.is_terminated():
            terminate_action = (
                next(
                    (
                        action
                        for action, results in (step.output.actions_and_results or [])
                        if action.action_type == ActionType.TERMINATE and any(result.success for result in results)
                    ),
                    None,
                )
                if step.output
                else None
            )
            failure_reason = (
                terminate_action.reasoning
                if terminate_action and terminate_action.reasoning
                else await self.get_failure_reason_for_task(task)
            )
            retry_outcome = await self._maybe_retry_multi_field_totp_after_rejection(
                task,
                step,
                page,
                scraped_page,
                failure_reason,
                getattr(terminate_action, "failure_categories", None),
                source="planned",
                intention=terminate_action.intention if terminate_action else None,
                response=terminate_action.response if terminate_action else None,
                matched_error_reasoning=[error.reasoning for error in (terminate_action.errors or [])]
                if terminate_action
                else [],
            )
            if retry_outcome == RetryOutcome.SECOND_REJECTION:
                failure_reason = SECOND_REJECTION_REASON
                if terminate_action and terminate_action.errors:
                    failure_reason = "; ".join(error.reasoning for error in terminate_action.errors)
            if retry_outcome != RetryOutcome.RETRIED:
                LOG.info(
                    "Step completed and terminated by the agent, marking task as terminated",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    **llm_response_log_metadata(step.output.model_dump() if step.output is not None else None),
                )
                last_step = await self.update_step(step, is_last=True)
                failure_category = app.AGENT_FUNCTION.classify_failure(failure_reason, status=TaskStatus.terminated)
                # handle_terminate_action already resolved the block's error_code_mapping against the
                # page and left the codes on the action. Persist them, as the sibling terminal paths
                # (terminate_check_goal, max_retries, max_steps) do: without this a mapped
                # termination reaches the customer webhook with an empty `errors`, indistinguishable
                # from an unmapped one, so the code is their only status-independent signal.
                task_errors = None
                if terminate_action and terminate_action.errors:
                    redacted_errors = _redacted_user_defined_errors(task, terminate_action.errors)
                    # execute_step already appends these errors, and update_task appends again.
                    existing_errors = {
                        (error.get("error_code"), error.get("reasoning"))
                        for error in (task.errors or [])
                        if isinstance(error, dict)
                    }
                    new_errors = [
                        error
                        for error in redacted_errors
                        if (error["error_code"], error["reasoning"]) not in existing_errors
                    ]
                    if new_errors:
                        task_errors = new_errors
                LOG.info(
                    "Task failure classified",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    organization_id=task.organization_id,
                    task_status="terminated",
                    failure_category=failure_category,
                    primary_failure_category=failure_category[0].get("category") if failure_category else None,
                    failure_category_source="code_level",
                    failure_category_path="terminate_extract_action",
                    error_codes=[error.error_code for error in terminate_action.errors]
                    if terminate_action and terminate_action.errors
                    else [],
                )
                await self.update_task(
                    task,
                    status=TaskStatus.terminated,
                    failure_reason=failure_reason,
                    errors=task_errors,
                    failure_category=failure_category,
                )
                return False, last_step, None
        # If the max steps are exceeded, mark the current step as the last step and conclude the task
        context = skyvern_context.current()
        override_max_steps_per_run = context.max_steps_override if context else None
        max_steps_per_run = (
            override_max_steps_per_run
            or task.max_steps_per_run
            or organization.max_steps_per_run
            or settings.MAX_STEPS_PER_RUN
        )

        # HACK: action block only have one step to execute without complete action, so we consider the task is
        # completed as long as the step is completed AND all recorded actions actually succeeded. Without the second
        # half, a tolerated action failure (which leaves the step completed) reports the block as successful and the
        # workflow continues as if the click or input happened.
        if isinstance(task_block, ActionBlock) and step.is_success() and not recovery_only:
            if _action_block_action_succeeded(step):
                LOG.info(
                    "Step completed for the action block, marking task as completed",
                    step_order=step.order,
                    step_retry=step.retry_index,
                    **llm_response_log_metadata(step.output.model_dump() if step.output is not None else None),
                )
                last_step = await self.update_step(step, is_last=True)
                await self.update_task(
                    task,
                    status=TaskStatus.completed,
                )
                return True, last_step, None
            LOG.warning(
                "Step completed for the action block but its actions did not all succeed, not completing the block",
                step_order=step.order,
                step_retry=step.retry_index,
                **llm_response_log_metadata(step.output.model_dump() if step.output is not None else None),
            )

        workflow_run_budget = await self._check_workflow_run_step_budget(organization, task)
        if workflow_run_budget is not None and workflow_run_budget[0] >= workflow_run_budget[1]:
            last_step = await self._terminate_for_workflow_run_step_budget(
                organization=organization,
                task=task,
                step=step,
                total_workflow_run_steps=workflow_run_budget[0],
                max_steps_per_workflow_run=workflow_run_budget[1],
            )
            return False, last_step, None

        if step.order + 1 >= max_steps_per_run and not recovery_only:
            LOG.info(
                "Step completed but max steps reached, marking task as failed",
                step_order=step.order,
                step_retry=step.retry_index,
                max_steps=max_steps_per_run,
            )
            last_step = await self.update_step(step, is_last=True)

            generated_failure_reason = await self.summary_failure_reason_for_max_steps(
                organization=organization,
                task=task,
                step=step,
                page=page,
                engine_selection=browser_state.engine_selection if browser_state is not None else None,
            )
            failure_reason = f"Reached the maximum steps ({max_steps_per_run}). Possible failure reasons: {generated_failure_reason.reasoning}"
            errors = [ReachMaxStepsError().model_dump()] + [
                error.model_dump() for error in generated_failure_reason.errors
            ]
            failure_category = generated_failure_reason.failure_categories or app.AGENT_FUNCTION.classify_failure(
                failure_reason, fallback_to_unknown=True, status=TaskStatus.failed
            )
            LOG.info(
                "Task failure classified",
                task_id=task.task_id,
                workflow_run_id=task.workflow_run_id,
                organization_id=task.organization_id,
                task_status="failed",
                failure_category=failure_category,
                primary_failure_category=failure_category[0].get("category") if failure_category else None,
                failure_category_source="llm" if generated_failure_reason.failure_categories else "code_level",
                failure_category_path="max_steps",
            )

            await self.update_task(
                task,
                status=TaskStatus.failed,
                failure_reason=failure_reason,
                errors=errors,
                failure_category=failure_category,
            )
            return False, last_step, None
        else:
            LOG.info(
                "Step completed, creating next step",
                step_order=step.order,
                step_retry=step.retry_index,
            )
            next_step = await app.DATABASE.tasks.create_step(
                task_id=task.task_id,
                order=step.order + 1,
                retry_index=0,
                organization_id=task.organization_id,
            )

            if step.order == int(max_steps_per_run * settings.LONG_RUNNING_TASK_WARNING_RATIO - 1):
                LOG.info(
                    "Long running task warning",
                    order=step.order,
                    max_steps=max_steps_per_run,
                    warning_ratio=settings.LONG_RUNNING_TASK_WARNING_RATIO,
                )
            return None, None, next_step

    async def handle_potential_OTP_actions(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        browser_state: BrowserState,
        json_response: dict[str, Any],
        allowed_credential_parameter_keys: Sequence[str] | None = None,
    ) -> tuple[dict[str, Any], list[Action]]:
        if not task.organization_id:
            return json_response, []

        reuse_plan = await _external_otp_reuse_plan(self, task, step, scraped_page, browser_state, json_response)
        if reuse_plan is not None:
            return reuse_plan

        if not task.totp_verification_url and not task.totp_identifier:
            return json_response, []

        should_verify_by_magic_link = json_response.get("should_verify_by_magic_link")
        place_to_enter_verification_code = json_response.get("place_to_enter_verification_code")
        should_enter_verification_code = json_response.get("should_enter_verification_code")

        # On a verification page with a configured OTP source, route a pure give-up into the
        # deterministic resolver so the 15-minute poll budget is reachable instead of being skipped.
        # Yields to magic-link verification: the fallback only forces the verification-code resolver
        # when magic-link verification is not requested.
        model_abandoning_verification = _model_is_abandoning_verification(json_response)
        should_resolve_verification_code = bool(place_to_enter_verification_code) and (
            bool(should_enter_verification_code) or (model_abandoning_verification and not should_verify_by_magic_link)
        )
        LOG.info(
            "OTP action gating",
            task_id=task.task_id,
            place_to_enter_verification_code=bool(place_to_enter_verification_code),
            should_enter_verification_code=bool(should_enter_verification_code),
            should_verify_by_magic_link=bool(should_verify_by_magic_link),
            model_abandoning_verification=model_abandoning_verification,
            resolving_verification_code=should_resolve_verification_code,
        )

        # If no OTP verification needed, return early to avoid unnecessary processing
        if (
            not should_verify_by_magic_link
            and not place_to_enter_verification_code
            and not should_enter_verification_code
        ):
            return json_response, []

        # The prompt has already selected the multi-field source and replaced its code with a decoy.
        # A complete decoy plan can execute directly when that source is ready.
        runtime_context = skyvern_context.current()
        workflow_run_id = getattr(task, "workflow_run_id", None)
        workflow_run_context = None
        if workflow_run_id and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
            workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
        multi_field_attempt = runtime_context.multi_field_totp.get(task.task_id) if runtime_context else None
        if runtime_context and multi_field_attempt is not None and multi_field_attempt.code_source == "external":
            cache_key = f"{task.task_id}_totp_cache"
            ready_code = normalize_multi_field_totp_code(
                runtime_context.totp_codes.get(cache_key), multi_field_attempt.expected_digits, task_id=task.task_id
            )
            if ready_code is None:
                runtime_context.totp_codes.pop(cache_key, None)
            else:
                runtime_context.totp_codes[cache_key] = ready_code
        multi_field_source_ready = bool(
            runtime_context
            and multi_field_attempt is not None
            and not skyvern_context.multi_field_totp_retry_budget_exhausted(task.task_id)
            and (
                task.task_id not in runtime_context.multi_field_totp_rejections
                or runtime_context.totp_codes.get(f"{task.task_id}_totp_cache")
            )
            and runtime_context.totp_codes.get(
                f"{task.task_id}_secret"
                if multi_field_attempt.code_source == "secret"
                else f"{task.task_id}_totp_cache"
            )
        )
        first_plan_actions = json_response.get("actions")
        if (
            should_resolve_verification_code
            and not should_verify_by_magic_link
            and isinstance(first_plan_actions, list)
            and multi_field_attempt is not None
            and _first_plan_carries_consumable_totp(
                first_plan_actions,
                multi_field_source_ready,
                multi_field_attempt,
                task_id=task.task_id,
                allow_partial=_planner_confirmed_verification_code_intent(json_response),
            )
            and (
                multi_field_attempt.code_source == "external"
                or extract_totp_from_navigation_inputs(task.navigation_payload) is None
            )
        ):
            LOG.info(
                "Keeping first-pass multi-field TOTP plan; skipping verification re-plan",
                task_id=task.task_id,
            )
            return json_response, []

        if (
            should_resolve_verification_code
            and not should_verify_by_magic_link
            and isinstance(first_plan_actions, list)
            and _first_plan_carries_single_field_credential_totp(
                first_plan_actions,
                workflow_run_context,
                getattr(runtime_context, "active_credential_parameter_key", None),
                allowed_credential_parameter_keys,
            )
            and extract_totp_from_navigation_inputs(task.navigation_payload) is None
        ):
            LOG.info("Keeping first-pass single-field credential TOTP plan", task_id=task.task_id)
            return json_response, []

        if should_resolve_verification_code:
            json_response = await self.handle_potential_verification_code(
                task,
                step,
                scraped_page,
                browser_state,
                json_response,
                allowed_credential_parameter_keys=allowed_credential_parameter_keys,
            )
            actions = parse_actions(
                task, step.step_id, step.order, scraped_page, _require_actions_payload(json_response)
            )
            # Parsed from the current scrape, so stamped here rather than by the caller: this return
            # shares its shape with the magic-link one below, which is runtime-derived and must stay
            # unstamped. Distinguishing them at the caller would mean guessing which branch ran.
            stamp_parsed_actions(actions)
            return ReplacedOTPPlan(json_response, actions)

        if should_verify_by_magic_link:
            actions = await self.handle_potential_magic_link(task, step, scraped_page, browser_state, json_response)
            return json_response, actions

        return json_response, []

    async def handle_potential_magic_link(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        browser_state: BrowserState,
        json_response: dict[str, Any],
    ) -> list[Action]:
        should_verify_by_magic_link = json_response.get("should_verify_by_magic_link")
        if not should_verify_by_magic_link:
            return []

        LOG.info("Handling magic link verification", task_id=task.task_id)
        otp_value = await poll_otp_value(
            organization_id=task.organization_id,
            task_id=task.task_id,
            workflow_run_id=task.workflow_run_id,
            otp_request_id=task.otp_request_id,
            totp_verification_url=task.totp_verification_url,
            totp_identifier=task.totp_identifier,
            expected_otp_type=OTPType.MAGIC_LINK,
            task_url=task.url,
        )
        if not otp_value or otp_value.get_otp_type() != OTPType.MAGIC_LINK:
            return []

        # always open a new tab to navigate to the magic link
        page = await browser_state.new_page()
        context = skyvern_context.ensure_context()
        # This tab is deliberately created and stays blank until the returned GotoUrlAction navigates it later.
        # The context.on("page") owner records it the instant new_page() joins the context, so retire it from
        # both download-popup registries now -- before add_magic_link_page, returning, or the later navigation --
        # so a delayed download credit cannot close the intentional magic-link tab. Idempotent.
        context.retire_intentional_page(task.task_id, page)
        context.add_magic_link_page(task.task_id, page)

        return [
            GotoUrlAction(
                reasoning="Navigating to the magic link URL to verify the login",
                intention="Navigating to the magic link URL to verify the login",
                url=otp_value.value,
                organization_id=task.organization_id,
                workflow_run_id=task.workflow_run_id,
                task_id=task.task_id,
                step_id=step.step_id,
                step_order=step.order,
                action_order=0,
                is_magic_link=True,
            ),
        ]

    async def handle_potential_verification_code(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        browser_state: BrowserState,
        json_response: dict[str, Any],
        allowed_credential_parameter_keys: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        # The caller decides when to resolve; place_to_enter_verification_code alone is sufficient.
        place_to_enter_verification_code = json_response.get("place_to_enter_verification_code")
        if not place_to_enter_verification_code:
            return json_response

        if skyvern_context.multi_field_totp_retry_budget_exhausted(
            task.task_id, log_refusal=True, workflow_run_id=task.workflow_run_id, step_id=step.step_id
        ):
            planned_actions = json_response.get("actions")
            terminal_actions = (
                [
                    action
                    for action in planned_actions
                    if isinstance(action, dict)
                    and str(action.get("action_type", "")).lower() in {"terminate", "complete", "wait"}
                ]
                if isinstance(planned_actions, list)
                else []
            )
            return {**json_response, "actions": terminal_actions}
        LOG.info("Need verification code")
        current_context = skyvern_context.current()
        attempt = current_context.multi_field_totp.get(task.task_id) if current_context else None
        rejection = current_context.multi_field_totp_rejections.get(task.task_id) if current_context else None
        held_code: UnconsumedOTPCode | None = None
        if attempt is not None or rejection is not None:
            expected_digits = (
                attempt.expected_digits
                if attempt is not None
                and _multi_field_totp_box_group(scraped_page, attempt.expected_digits) is not None
                else rejection.expected_digits
                if rejection is not None
                else None
            )
            otp_value = await resolve_otp_value(
                task,
                expected_otp_type=OTPType.TOTP,
                created_after=(rejection.rejected_code_obtained_at or rejection.rejected_at) if rejection else None,
                rejected_code_hash=rejection.rejected_code_hash if rejection else None,
                allowed_credential_parameter_keys=allowed_credential_parameter_keys,
                multi_field_expected_digits=expected_digits,
                page_url=scraped_page.url,
                otp_caller="agent_step",
            )
        else:
            if current_context is not None:
                held_code = _unconsumed_otp_code(current_context, task.task_id)
            if held_code is not None:
                LOG.info(
                    "Reusing the verification code fetched before the code field rendered",
                    task_id=task.task_id,
                    code_age_seconds=round(time.time() - held_code.obtained_at, 1),
                )
                otp_value = OTPValue(value=held_code.value, type=OTPType.TOTP)
            else:
                otp_value = await resolve_otp_value(
                    task,
                    expected_otp_type=OTPType.TOTP,
                    allowed_credential_parameter_keys=allowed_credential_parameter_keys,
                    page_url=scraped_page.url,
                    otp_caller="agent_step",
                )

        if not otp_value or otp_value.get_otp_type() != OTPType.TOTP:
            if (
                attempt is not None
                or rejection is not None
                or (
                    current_context is not None
                    and current_context.multi_field_totp_rejected_candidates.get(task.task_id)
                )
            ):
                return {**_replace_multi_field_totp_prompt_code(task.task_id, json_response), "actions": []}
            return _plan_without_unresolved_code_entry(task, json_response, otp_value)

        if current_context is not None and not otp_value.from_credential_seed:
            code_digits = (
                attempt.expected_digits
                if attempt
                else len(skyvern_context.strip_multi_field_totp_code_separators(otp_value.value))
            )
            has_box_inputs = multi_field_totp_candidate_input_count(scraped_page) >= 2
            if attempt is not None or rejection is not None or has_box_inputs:
                skyvern_context.register_multi_field_totp_candidate(
                    otp_value.value, task_id=task.task_id, for_multi_field=True
                )
            group = _multi_field_totp_box_group(
                scraped_page, len(skyvern_context.strip_multi_field_totp_code_separators(otp_value.value))
            )
            if attempt is not None or rejection is not None or group is not None:
                code_digits = (
                    rejection.expected_digits if rejection else len(group) if group is not None else code_digits
                )
                external_code = normalize_multi_field_totp_code(otp_value.value, code_digits, task_id=task.task_id)
                if external_code is None:
                    return {**_replace_multi_field_totp_prompt_code(task.task_id, json_response), "actions": []}
                otp_value = otp_value.model_copy(update={"value": external_code})
            elif has_box_inputs and not skyvern_context.is_supported_multi_field_totp_code(otp_value.value):
                normalize_multi_field_totp_code(otp_value.value, task_id=task.task_id)
                return {**_replace_multi_field_totp_prompt_code(task.task_id, json_response), "actions": []}
        # A carried-over code keeps its original fetch time, so passing it to another plan cannot
        # stretch either its reuse window or the rejection timing derived from it.
        external_code_obtained_at = (
            None
            if otp_value.from_credential_seed
            else (held_code.obtained_at if held_code is not None else time.time())
        )
        if current_context is not None:
            if otp_value.from_credential_seed:
                current_context.seed_generated_totp_values.setdefault(task.task_id, set()).add(otp_value.value)
            elif task.task_id in current_context.seed_generated_totp_values:
                current_context.seed_generated_totp_values[task.task_id].discard(otp_value.value)
            attempt = current_context.multi_field_totp.get(task.task_id)
            if attempt is not None:
                code_source = "secret" if otp_value.from_credential_seed else "external"
                if attempt.code_source != code_source or (
                    code_source == "external"
                    and current_context.totp_codes.get(f"{task.task_id}_totp_cache") != otp_value.value
                ):
                    current_context.reset_attempt(task.task_id)
                attempt.code_source = code_source
                if code_source == "external":
                    if attempt.external_code_obtained_at is None:
                        attempt.external_code_obtained_at = external_code_obtained_at
                    current_context.totp_codes[f"{task.task_id}_totp_cache"] = otp_value.value
                    current_context.register_secret_value(otp_value.value)
                current_context.totp_codes[task.task_id] = attempt.hint_code
                current_context.unconsumed_otp_codes.pop(task.task_id, None)
            else:
                current_context.totp_codes[task.task_id] = otp_value.value
                if external_code_obtained_at is None:
                    # Seed-generated codes are regenerated on demand, so there is nothing to carry.
                    current_context.unconsumed_otp_codes.pop(task.task_id, None)
                else:
                    current_context.unconsumed_otp_codes[task.task_id] = UnconsumedOTPCode(
                        value=otp_value.value, obtained_at=external_code_obtained_at
                    )

        build_result = await self._build_extract_action_prompt(
            task,
            step,
            browser_state,
            scraped_page,
            verification_code_check=False,
        )
        if current_context is not None and attempt is None and external_code_obtained_at is not None:
            armed_attempt = current_context.multi_field_totp.get(task.task_id)
            if (
                armed_attempt is not None
                and armed_attempt.code_source == "external"
                and current_context.totp_codes.get(f"{task.task_id}_totp_cache") == otp_value.value
            ):
                armed_attempt.external_code_obtained_at = min(
                    external_code_obtained_at,
                    armed_attempt.external_code_obtained_at
                    if armed_attempt.external_code_obtained_at is not None
                    else external_code_obtained_at,
                )
        extract_action_prompt = build_result.prompt
        use_caching = build_result.use_caching
        prompt_name = build_result.prompt_name
        without_page_information = build_result.without_page_information
        llm_key_override = task.llm_key
        if await service_utils.is_cua_task(task=task):
            llm_key_override = None
        llm_api_handler = LLMAPIHandlerFactory.get_override_llm_api_handler(
            llm_key_override, default=get_org_aware_primary_llm_api_handler()
        )
        # Add caching flag to context for monitoring
        if use_caching:
            context = skyvern_context.current()
            if context:
                context.use_prompt_caching = True

        return await llm_api_handler(
            prompt=extract_action_prompt,
            step=step,
            screenshots=[] if without_page_information else scraped_page.screenshots,
            prompt_name=prompt_name,
            system_prompt=task.workflow_system_prompt,
        )

    @staticmethod
    async def get_task_errors(task: Task) -> list[UserDefinedError]:
        steps = await app.DATABASE.tasks.get_task_steps(task_id=task.task_id, organization_id=task.organization_id)
        errors = []
        for step in steps:
            if step.output and step.output.errors:
                errors.extend(step.output.errors)

        return errors

    @staticmethod
    async def update_task_errors_from_detailed_output(
        task: Task, detailed_step_output: DetailedAgentStepOutput
    ) -> Task:
        task_errors = task.errors
        step_errors = detailed_step_output.extract_errors() or []
        if step_errors:
            task_errors.extend(_redacted_user_defined_errors(task, step_errors))

        return await app.DATABASE.tasks.update_task(
            task_id=task.task_id,
            organization_id=task.organization_id,
            errors=task_errors,
        )

    @staticmethod
    async def _fetch_data_extraction_summary_response(task: Task, step: Step) -> dict[str, Any]:
        context = skyvern_context.ensure_context()
        local_datetime_str = datetime.now(context.tz_info).isoformat()
        capped_schema = truncate_extraction_schema(task.extracted_information_schema)
        summary_kwargs: dict[str, Any] = {
            "data_extraction_goal": task.data_extraction_goal,
            "data_extraction_schema": capped_schema,
            "local_datetime": local_datetime_str,
        }
        prompt = prompt_engine.load_prompt("data-extraction-summary", **summary_kwargs)
        prompt, post_ceiling_kwargs = enforce_prompt_ceiling_tracked(
            prompt,
            prompt_engine=prompt_engine,
            template_name="data-extraction-summary",
            kwargs=summary_kwargs,
        )

        workflow_run_id = context.workflow_run_id if context else None
        cache_key: str | None = None
        lookup_result: extraction_cache.LookupResult | None = None
        try:
            cache_key = extraction_cache.compute_cache_key(
                call_path="agent",
                data_extraction_goal=task.data_extraction_goal,
                extracted_information_schema=post_ceiling_kwargs["data_extraction_schema"],
                llm_key=None,
                workflow_system_prompt=task.workflow_system_prompt,
            )
            lookup_result = extraction_cache.lookup(workflow_run_id, cache_key)
        except Exception:
            LOG.warning(
                "data-extraction-summary cache lookup failed",
                workflow_run_id=workflow_run_id,
                cache_key=cache_key,
                cache_hit=False,
                cache_scope=extraction_cache.SCOPE_RUN,
                cache_age_seconds=None,
                fallback_reason=extraction_cache.FALLBACK_LOOKUP_ERROR,
                cache_path="agent",
                exc_info=True,
            )

        if lookup_result is not None and lookup_result.hit and isinstance(lookup_result.value, dict):
            LOG.info(
                "data-extraction-summary cache hit — skipping LLM call",
                workflow_run_id=workflow_run_id,
                cache_key=cache_key,
                cache_hit=True,
                cache_scope=lookup_result.scope,
                cache_age_seconds=lookup_result.age_seconds,
                fallback_reason=None,
                cache_path="agent",
            )
            data_extraction_summary_resp = lookup_result.value
        else:
            if lookup_result is not None and lookup_result.hit and not isinstance(lookup_result.value, dict):
                LOG.warning(
                    "data-extraction-summary cache hit returned non-dict value; falling through to LLM",
                    workflow_run_id=workflow_run_id,
                    cache_key=cache_key,
                    value_type=type(lookup_result.value).__name__,
                    cache_path="agent",
                )
            elif lookup_result is not None:
                LOG.info(
                    "data-extraction-summary cache miss",
                    workflow_run_id=workflow_run_id,
                    cache_key=cache_key,
                    cache_hit=False,
                    cache_scope=lookup_result.scope,
                    cache_age_seconds=None,
                    fallback_reason=lookup_result.fallback_reason,
                    cache_path="agent",
                )

            data_extraction_summary_resp = await get_org_aware_primary_llm_api_handler(
                default=app.EXTRACTION_LLM_API_HANDLER
            )(
                prompt=prompt,
                step=step,
                prompt_name="data-extraction-summary",
                system_prompt=task.workflow_system_prompt,
            )
            if cache_key and isinstance(data_extraction_summary_resp, dict):
                extraction_cache.store(workflow_run_id, cache_key, data_extraction_summary_resp)

        if data_extraction_summary_resp is None:
            raise RuntimeError(
                "data_extraction_summary_resp unexpectedly None after cache/LLM block "
                f"(workflow_run_id={workflow_run_id!r}, cache_key={cache_key!r})"
            )
        return data_extraction_summary_resp

    @staticmethod
    async def create_extract_action(
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        prefetched_summary_task: asyncio.Task[dict[str, Any]] | None = None,
    ) -> ExtractAction:
        if prefetched_summary_task is not None:
            try:
                data_extraction_summary_resp = await prefetched_summary_task
            except Exception as exc:
                LOG.warning(
                    "Prefetched extraction summary failed, falling back to inline call",
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                data_extraction_summary_resp = await ForgeAgent._fetch_data_extraction_summary_response(task, step)
        else:
            data_extraction_summary_resp = await ForgeAgent._fetch_data_extraction_summary_response(task, step)
        return ExtractAction(
            reasoning=data_extraction_summary_resp.get("summary", "Extracting information from the page"),
            data_extraction_goal=task.data_extraction_goal,
            data_extraction_schema=task.extracted_information_schema,
            organization_id=task.organization_id,
            task_id=task.task_id,
            workflow_run_id=task.workflow_run_id,
            step_id=step.step_id,
            step_order=step.order,
            action_order=0,
            confidence_float=1.0,
        )

    @staticmethod
    def step_has_completed_goal(detailed_agent_step_output: DetailedAgentStepOutput) -> bool:
        if not detailed_agent_step_output.actions_and_results:
            return False

        last_action, last_action_results = detailed_agent_step_output.actions_and_results[-1]
        if last_action.action_type not in [ActionType.COMPLETE, ActionType.EXTRACT]:
            return False

        return any(action_result.success for action_result in last_action_results)

    async def _run_data_extraction_after_complete_action(
        self,
        task: Task,
        step: Step,
        scraped_page: ScrapedPage,
        working_page: Page,
    ) -> Task:
        """
        Run the extraction flow when a task with a data extraction goal completes during parallel verification.
        """
        refreshed_task = await app.DATABASE.tasks.get_task(task.task_id, task.organization_id)
        if refreshed_task:
            task = refreshed_task

        extract_action = await self.create_extract_action(task, step, scraped_page)
        extract_results = await ActionHandler.handle_action(scraped_page, task, step, working_page, extract_action)
        await app.AGENT_FUNCTION.post_action_execution(extract_action)

        if step.output is None:
            step.output = AgentStepOutput(action_results=[], actions_and_results=[], errors=[])
        if step.output.action_results is None:
            step.output.action_results = []
        if step.output.actions_and_results is None:
            step.output.actions_and_results = []

        step.output.action_results.extend(extract_results)
        step.output.actions_and_results.append((extract_action, extract_results))

        return task
