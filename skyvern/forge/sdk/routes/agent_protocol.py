import asyncio
import base64
import binascii
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Annotated, Any, TypeVar
from urllib.parse import parse_qs, urlparse

import structlog
import yaml
from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    Form,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi import status as http_status
from fastapi.responses import StreamingResponse
from opentelemetry import trace
from pydantic import BaseModel, StringConstraints, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.types import Receive, Scope, Send

from skyvern import analytics
from skyvern._version import __version__
from skyvern.analytics import get_oss_version
from skyvern.config import settings
from skyvern.constants import EMBER_RUN_CREATOR, SCRUBBED_VALUE
from skyvern.exceptions import (
    DisabledBlockExecutionError,
    MissingBrowserAddressError,
    SkyvernHTTPException,
    WorkflowNotFound,
    get_user_facing_exception_message,
)
from skyvern.forge import app
from skyvern.forge.agent_functions import AuditEvent, record_request_audit_event
from skyvern.forge.sdk.api.crypto import calculate_sha256
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.custom_llm_registry import (
    CUSTOM_LLM_KEY_PREFIX,
    ensure_custom_llm_registered_for_org,
    is_custom_llm_key,
    load_custom_llm_configs_for_organization,
)
from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
from skyvern.forge.sdk.api.llm.us_only import us_only_default_llm_key
from skyvern.forge.sdk.artifact.har_encryption import may_hold_sealed_har
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactSignedUrl, ArtifactType
from skyvern.forge.sdk.artifact.signing import (
    ARTIFACT_URL_EXPIRY_SECONDS,
    ARTIFACT_URL_EXPIRY_SECONDS_MAX,
    ARTIFACT_URL_EXPIRY_SECONDS_MIN,
    ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS,
    S3_DOWNLOAD_FALLBACK_PREFIX,
    S3_SESSION_FALLBACK_PREFIX,
    ArtifactHmacKeyring,
    S3ArtifactFallback,
    decode_s3_artifact_fallback,
    parse_keyring,
    sign_s3_artifact_fallback_url,
    verify_artifact_signature,
)
from skyvern.forge.sdk.artifact.storage.base import (
    StoredObjectChangedError,
    StoredObjectStream,
    StreamingArtifactStorage,
    artifact_filename_from_uri,
)
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.client_disconnect import cancel_on_disconnect
from skyvern.forge.sdk.core.curl_converter import curl_to_http_request_block_params
from skyvern.forge.sdk.core.permissions.permission_checker_factory import PermissionCheckerFactory
from skyvern.forge.sdk.core.run_submission_gate import OPENAPI_SHED_RESPONSE, run_submission_slot
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.enums import (
    OrganizationAuthTokenType,
    WorkflowRunTriggerType,
    is_recipe_billing_workflow_run_trigger_type,
)
from skyvern.forge.sdk.db.exceptions import OTPRequestAlreadyBoundError, RunsListSearchCanceled
from skyvern.forge.sdk.db.list_totals import LIST_TOTAL_DEADLINE_SECONDS, ListTotal
from skyvern.forge.sdk.db.repositories.folders import FolderWorkflowSetChangedError
from skyvern.forge.sdk.db.repositories.tags import (
    RunTagWorkflowRunMismatch,
    TagValueAlreadyExists,
    TagValueRenameCollision,
    TagValueRenameResult,
)
from skyvern.forge.sdk.db.repositories.workflow_runs import (
    RUN_INPUT_SEARCH_ACCESS,
    RUNS_LIST_STATEMENT_TIMEOUT_SECONDS,
    RunInputSearchAccess,
    is_indexed_runs_list_search_key,
)
from skyvern.forge.sdk.db.repositories.workflows import WorkflowCreationLockTimeout, WorkflowFolderChangedError
from skyvern.forge.sdk.db.statement_timeout import is_statement_timeout
from skyvern.forge.sdk.enterprise_features import collect_enterprise_gated_run_features
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.experimentation.legacy_engines import (
    ENGINE_CHOICE_DISABLED_ERROR_CODE,
    LEGACY_ENGINE_DISABLED_ERROR_CODE,
    engine_flags,
)
from skyvern.forge.sdk.experimentation.workflow_block_engine import effective_default_engine
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.routes.code_samples import (
    BULK_CANCEL_RUNS_CODE_SAMPLE_PYTHON,
    BULK_CANCEL_RUNS_CODE_SAMPLE_TS,
    CANCEL_RUN_CODE_SAMPLE_PYTHON,
    CANCEL_RUN_CODE_SAMPLE_TS,
    CREATE_WORKFLOW_CODE_SAMPLE_CURL,
    CREATE_WORKFLOW_CODE_SAMPLE_PYTHON,
    CREATE_WORKFLOW_CODE_SAMPLE_TS,
    DELETE_WORKFLOW_CODE_SAMPLE_PYTHON,
    DELETE_WORKFLOW_CODE_SAMPLE_TS,
    GET_RUN_CODE_SAMPLE_PYTHON,
    GET_RUN_CODE_SAMPLE_TS,
    GET_RUN_TIMELINE_CODE_SAMPLE_PYTHON,
    GET_RUN_TIMELINE_CODE_SAMPLE_TS,
    GET_WORKFLOWS_CODE_SAMPLE_PYTHON,
    GET_WORKFLOWS_CODE_SAMPLE_TS,
    RETRY_RUN_WEBHOOK_CODE_SAMPLE_PYTHON,
    RETRY_RUN_WEBHOOK_CODE_SAMPLE_TS,
    RUN_TASK_CODE_SAMPLE_PYTHON,
    RUN_TASK_CODE_SAMPLE_TS,
    RUN_WORKFLOW_CODE_SAMPLE_PYTHON,
    RUN_WORKFLOW_CODE_SAMPLE_TS,
    UPDATE_WORKFLOW_CODE_SAMPLE_CURL,
    UPDATE_WORKFLOW_CODE_SAMPLE_PYTHON,
    UPDATE_WORKFLOW_CODE_SAMPLE_TS,
)
from skyvern.forge.sdk.routes.otp_bound import OTP_BOUND_ROUTE, is_otp_bound_route
from skyvern.forge.sdk.routes.pagination import MAX_INT4, MAX_PAGE, MAX_PAGE_SIZE
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router, legacy_v2_router
from skyvern.forge.sdk.routes.trigger_type import (
    caps_run_response_values,
    workflow_build_source_from_user_agent,
    workflow_run_trigger_type_from_user_agent,
)
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestionBase, AISuggestionRequest
from skyvern.forge.sdk.schemas.files import FilePages, UploadedFileSignedUrl
from skyvern.forge.sdk.schemas.organizations import (
    GetOrganizationAPIKeysResponse,
    GetOrganizationsResponse,
    Organization,
    OrganizationUpdate,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import is_external_cdp_session
from skyvern.forge.sdk.schemas.prompts import CreateFromPromptRequest
from skyvern.forge.sdk.schemas.task_generations import GenerateTaskRequest, TaskGeneration
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, TaskV2Request
from skyvern.forge.sdk.schemas.tasks import (
    CreateTaskResponse,
    ModelsResponse,
    OrderBy,
    SortDirection,
    Task,
    TaskRequest,
    TaskResponse,
    TaskStatus,
)
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunTimeline
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.artifact_read_access import artifact_access_key, authorize_artifact_read
from skyvern.forge.sdk.services.browser_session_artifacts import (
    ACTION_METADATA,
    STEP_METADATA,
    TASK_V2_METADATA,
    BrowserSessionArtifactAccess,
    ChildRunArtifactCache,
    browser_session_artifact_access,
    browser_session_artifact_read,
    cache_child_run_artifact_access,
    child_run_artifact_access,
    redact_descendant_entity,
    redact_workflow_run_artifact_rows,
)
from skyvern.forge.sdk.services.browser_session_redaction import (
    BrowserSessionAddressResponse,
    redact_browser_session_addresses,
)
from skyvern.forge.sdk.services.data_schema_suggestion import (
    build_data_schema_prompt,
    cap_descriptions,
    repeats_instructions,
)
from skyvern.forge.sdk.services.request_principal import (
    INTERACTIVE_HUMAN_AUTH_KINDS,
    AuthKind,
    RequestPrincipal,
    get_request_principal,
    human_user_id,
    reject_non_admin_api_key_secret_access,
)
from skyvern.forge.sdk.services.request_reads import (
    RunStatusLinkCapture,
    capture_run_status_links,
    note_artifact_reads,
    note_read,
)
from skyvern.forge.sdk.services.route_authorization import require_request_actions
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.workflow.block_inputs import get_open_approval, record_answer
from skyvern.forge.sdk.workflow.browser_profile_key import build_workflow_browser_session_storage_key_from_digest
from skyvern.forge.sdk.workflow.code_block_warnings import code_block_warnings
from skyvern.forge.sdk.workflow.definition_limits import WorkflowDefinitionLimitError, validate_identity_template_source
from skyvern.forge.sdk.workflow.exceptions import (
    FailedToCreateWorkflow,
    FailedToUpdateWorkflow,
    InvalidTemplateWorkflowPermanentId,
    WorkflowDefinitionValidationException,
)
from skyvern.forge.sdk.workflow.models.agent_step_data_flow import tool_options_with_data_flow
from skyvern.forge.sdk.workflow.models.agent_step_tools import AgentStepToolOption
from skyvern.forge.sdk.workflow.models.block import ComputerUseBlock, get_all_blocks
from skyvern.forge.sdk.workflow.models.parameter import (
    CredentialParameter,
    WorkflowParameter,
    WorkflowParameterType,
    is_secret_input_parameter,
)
from skyvern.forge.sdk.workflow.models.tags import (
    EVENT_INPUTS_RUN_TAG_KEY,
    EVERY_INPUT,
    CallerType,
    TagSource,
    TagWriteContext,
    event_inputs_of_run,
)
from skyvern.forge.sdk.workflow.models.validators import is_reserved_tag_key
from skyvern.forge.sdk.workflow.models.workflow import (
    WORKFLOW_HUMAN_SAVE,
    RunWorkflowResponse,
    Workflow,
    WorkflowRequestBody,
    WorkflowRun,
    WorkflowRunResponseBase,
    WorkflowRunStatus,
    WorkflowRunWithWorkflowResponse,
    add_save_notices,
    viewer_saved_workflow,
    workflow_run_status_for_reads,
)
from skyvern.forge.sdk.workflow.private_settings import workflow_for_reader
from skyvern.forge.sdk.workflow.retry_policy import is_retry_pending
from skyvern.forge.sdk.workflow.secret_encryption import mask_workflow_for_api
from skyvern.forge.sdk.workflow.service import (
    NEW_WORKFLOW_MASK_SECRETS,
    TimelineDownloads,
    block_image_ids,
    cap_action_payloads,
    capped_task_v1_response,
    capped_task_v2,
    log_if_mask_changes_step_address,
    mask_redacted_inputs_in_actions,
    mask_redacted_inputs_in_step,
    mask_redacted_inputs_in_timeline,
    note_returned_run_status_links,
    one_time_code_markers,
    redact_one_time_code_actions,
    redact_one_time_code_step,
    redacted_input_values_for_stored_run,
    run_selection_blocks,
    secret_masked_run_parameters,
)
from skyvern.forge.sdk.workflow.validation import (
    WorkflowProblem,
    WorkflowValidationResult,
    WorkflowValidationTooComplex,
    ensure_workflow_validation_limits,
    validate_stored_workflow,
    validate_workflow_definition,
    with_code_block_warnings,
)
from skyvern.schemas.artifacts import EntityType, entity_type_to_param
from skyvern.schemas.folders import Folder, FolderCreate, FolderUpdate, UpdateWorkflowFolderRequest
from skyvern.schemas.runs import (
    BROWSER_ADDRESS_SERVER_ASSIGNED_CONTEXT_KEY,
    BROWSER_SESSION_SERVER_ASSIGNED_CONTEXT_KEY,
    CUA_ENGINES,
    MAX_SEARCH_FETCH_LIMIT,
    BlockRunRequest,
    BlockRunResponse,
    BrowserTypeOption,
    BulkCancelRunsRequest,
    BulkCancelRunsResponse,
    ProxyLocationInput,
    RunEngine,
    RunResponse,
    RunStatus,
    RunType,
    TaskRunListItem,
    TaskRunRequest,
    TaskRunResponse,
    UploadFileResponse,
    WorkflowRunRequest,
    WorkflowRunResponse,
    read_browser_type,
    supported_browser_type_options,
)
from skyvern.schemas.tags import (
    RunTagHistoryResponse,
    RunTagsBatchRequest,
    RunTagsBatchResponse,
    RunTagsResponse,
    RunTagSuggestionsResponse,
    TagApplyRequest,
    TagHistoryItem,
    TagHistoryResponse,
    TagItem,
    TagKey,
    TagKeyDeleteResponse,
    TagKeyUpdate,
    TagResponse,
    TagsResponse,
    TagValue,
    TagValueCreate,
    TagValueDelete,
    TagValueDeleteResponse,
    TagValueRename,
    TagValueRenameResponse,
    TagValueUpdate,
    WorkflowTagsBatchRequest,
    WorkflowTagsBatchResponse,
    _assert_user_key_writable,
)
from skyvern.schemas.webhooks import RetryRunWebhookRequest, RunWebhookReplayResponse
from skyvern.schemas.workflows import (
    DEFAULT_LISTED_WORKFLOW_STATUSES,
    BlockType,
    WorkflowCreateYAMLRequest,
    WorkflowRequest,
    WorkflowStatus,
    sanitize_workflow_yaml_with_references,
)
from skyvern.services import (
    block_service,
    file_pages_service,
    run_service,
    task_v1_service,
    task_v2_service,
    uploaded_file_service,
    workflow_service,
)
from skyvern.services.file_pages_service import FILE_NO_LONGER_AVAILABLE
from skyvern.services.pdf_import_service import pdf_import_service
from skyvern.services.strict_otp_terminalization import fail_unclaimed_strict_task_v2
from skyvern.utils.content_disposition import build_attachment_disposition
from skyvern.utils.json_response import CompactJSONResponse, dumps_compact_json
from skyvern.utils.organization_slug import is_org_slug_unique_violation
from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER
from skyvern.utils.url_validators import validate_webhook_url
from skyvern.utils.yaml_loader import format_yaml_error, safe_load_workflow_definition_no_dates
from skyvern.webeye.actions.actions import Action
from skyvern.webeye.real_browser_manager import runtime_supports_browser_type_selection

LOG = structlog.get_logger()


async def _redact_browser_session_addresses(
    responses: Sequence[BrowserSessionAddressResponse],
    organization_id: str,
    *,
    task_v2_browser_session_id: str | None = None,
) -> None:
    await redact_browser_session_addresses(
        responses,
        organization_id,
        app.AGENT_FUNCTION,
        get_request_principal(),
        task_v2_browser_session_id=task_v2_browser_session_id,
    )


# Every OrganizationUpdate input has one corresponding persisted organization field.
ORGANIZATION_UPDATE_AUDIT_FIELD_MAP = {
    "slug": "slug",
    "max_steps_per_run": "max_steps_per_run",
    "max_steps_per_workflow_run": "max_steps_per_workflow_run",
    "clear_max_steps_per_workflow_run": "max_steps_per_workflow_run",
    "max_retries_per_step": "max_retries_per_step",
    "webhook_callback_url": "webhook_callback_url",
    "artifact_url_expiry_seconds": "artifact_url_expiry_seconds",
    "clear_artifact_url_expiry_seconds": "artifact_url_expiry_seconds",
    "default_llm_key": "default_llm_key",
    "clear_default_llm_key": "default_llm_key",
    "default_secondary_llm_key": "default_secondary_llm_key",
    "clear_default_secondary_llm_key": "default_secondary_llm_key",
}

FORCE_TASK_V1_MAX_STEPS = 25

_create_from_prompt_adapter: TypeAdapter[CreateFromPromptRequest] = TypeAdapter(CreateFromPromptRequest)


async def _validate_enterprise_gated_task_run_features(
    *,
    organization_id: str,
    engine: RunEngine | None = None,
    model: dict[str, Any] | None = None,
) -> None:
    feature_names = collect_enterprise_gated_run_features(engine=engine, model=model)
    if not feature_names:
        return

    try:
        await app.AGENT_FUNCTION.validate_enterprise_feature_access(
            organization_id=organization_id,
            feature_names=feature_names,
        )
    except DisabledBlockExecutionError as e:
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail=get_user_facing_exception_message(e),
        ) from e


def _schedule_task_run_created(
    background_tasks: BackgroundTasks,
    *,
    organization_id: str,
    run_id: str,
    run_type: RunType,
    caller_type: CallerType,
) -> None:
    background_tasks.add_task(
        app.AGENT_FUNCTION.on_run_created,
        organization_id=organization_id,
        run_id=run_id,
        run_type=run_type,
        caller_type=caller_type,
    )


class AISuggestionType(str, Enum):
    DATA_SCHEMA = "data_schema"


async def _assert_files_attachable(file_ids: list[str] | None, organization_id: str) -> None:
    if not file_ids:
        return
    try:
        await uploaded_file_service.assert_files_attachable(file_ids=file_ids, organization_id=organization_id)
    except uploaded_file_service.FileNotAttachable as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def _require_unambiguous_otp_admission(request: Request, otp_request_id: str | None) -> None:
    guarded = is_otp_bound_route(request)
    if guarded and otp_request_id is None:
        raise HTTPException(status_code=400, detail="otp_request_id is required on the otp-bound run endpoint")
    if not guarded and otp_request_id is not None:
        raise HTTPException(status_code=400, detail="otp_request_id is accepted only on the otp-bound run endpoint")
    if otp_request_id is not None and not app.AGENT_FUNCTION.strict_otp_execution_available():
        raise HTTPException(status_code=501, detail="Strict OTP execution is not supported by this deployment")


async def _fail_unclaimed_strict_task_v2(task_v2: TaskV2, organization_id: str) -> None:
    if task_v2.otp_request_id is not None and task_v2.workflow_run_id is not None:
        await fail_unclaimed_strict_task_v2(
            task_v2_id=task_v2.observer_cruise_id,
            organization_id=organization_id,
            workflow_run_id=task_v2.workflow_run_id,
        )


def _require_strict_local_browser_inputs(run_request: object, otp_request_id: str | None) -> None:
    if otp_request_id is None:
        return
    unsupported = [
        field
        for field in ("browser_session_id", "browser_profile_id", "browser_address", "browser_type")
        if getattr(run_request, field, None) is not None
    ]
    if getattr(run_request, "reuse_browser_session", None) is True:
        unsupported.append("reuse_browser_session")
    if unsupported:
        raise HTTPException(
            status_code=400,
            detail=(
                "Strict OTP runs require a fresh local worker-owned browser; unsupported resource fields: "
                + ", ".join(unsupported)
            ),
        )


################# /v1 Endpoints #################
@base_router.post(
    "/run/tasks",
    tags=["Agents"],
    openapi_extra={
        "x-hidden": True,
        "x-fern-sdk-method-name": "run_task",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": RUN_TASK_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": RUN_TASK_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Run a task",
    summary="Run a task",
    responses={
        200: {"description": "Successfully run task"},
        400: {"description": "Invalid agent engine"},
    },
)
@base_router.post("/run/tasks/", include_in_schema=False)
@base_router.post("/otp-bound/run/tasks", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
@base_router.post("/otp-bound/run/tasks/", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
async def run_task(
    request: Request,
    background_tasks: BackgroundTasks,
    run_request: TaskRunRequest,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_api_key: Annotated[str | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> TaskRunResponse:
    _require_unambiguous_otp_admission(request, run_request.otp_request_id)
    _require_strict_local_browser_inputs(run_request, run_request.otp_request_id)
    task_v1_service.reject_masked_extra_http_headers(run_request.extra_http_headers)
    current_org = caller.organization
    if run_request.webhook_url:
        run_request.webhook_url = validate_webhook_url(run_request.webhook_url)
    analytics.capture("skyvern-oss-run-task", data={"url": run_request.url})
    await PermissionCheckerFactory.get_instance().check(current_org, browser_session_id=run_request.browser_session_id)
    await app.RATE_LIMITER.rate_limit_submit_run(current_org.organization_id)
    await _assert_files_attachable(run_request.file_ids, current_org.organization_id)

    skyvern_ctx = skyvern_context.current()
    # Per-request distinct_id makes the TTLCache effectively single-use here; that's the
    # price of true %-rollout randomization on a flag that's only checked once per request.
    forced_to_v1 = False
    force_task_v1_distinct_id = (
        skyvern_ctx.request_id if skyvern_ctx and skyvern_ctx.request_id else current_org.organization_id
    )
    if (
        run_request.engine == RunEngine.skyvern_v2
        and not run_request.publish_workflow
        and await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
            "FORCE_TASK_V1",
            force_task_v1_distinct_id,
            properties={"organization_id": current_org.organization_id},
        )
    ):
        cap = FORCE_TASK_V1_MAX_STEPS
        if current_org.max_steps_per_run is not None:
            cap = min(cap, current_org.max_steps_per_run)
        log_extra: dict[str, Any] = {}
        if run_request.run_with:
            log_extra["dropped_run_with"] = run_request.run_with
        LOG.info(
            "FORCE_TASK_V1 flag set; routing to v1 engine",
            organization_id=current_org.organization_id,
            requested_max_steps=run_request.max_steps,
            org_max_steps_per_run=current_org.max_steps_per_run,
            effective_cap=cap,
            **log_extra,
        )
        run_request.engine = RunEngine.skyvern_v1
        forced_to_v1 = True
        if not run_request.max_steps or run_request.max_steps > cap:
            run_request.max_steps = cap

    await _validate_enterprise_gated_task_run_features(
        organization_id=current_org.organization_id,
        engine=run_request.engine,
        model=run_request.model,
    )

    if run_request.engine in CUA_ENGINES or run_request.engine in (RunEngine.skyvern_v1, RunEngine.skyvern_v3):
        # The V1 / CUA task engines build a legacy TaskRequest that carries no browser-memory controls,
        # so these run-level fields would silently no-op. Reject them explicitly rather than accept-and-
        # ignore; skyvern_v2 honors both via initialize_task_v2. V1/CUA parity is deferred (SKY-12644).
        if run_request.browser_profile_id is not None:
            raise HTTPException(
                status_code=400,
                detail="browser_profile_id is not supported for the skyvern_v1 or CUA task engines; use engine=skyvern_v2.",
            )
        if run_request.start_fresh_browser:
            raise HTTPException(
                status_code=400,
                detail="start_fresh_browser is not supported for the skyvern_v1 or CUA task engines; use engine=skyvern_v2.",
            )
        # create task v1
        # Task generation derives the data extraction goal (and schema) from the
        # prompt; it must run whether or not the caller supplied a url, otherwise
        # a run with a url completes without ever extracting output. The caller's
        # url and prompt still win for navigation.
        url = run_request.url
        data_extraction_goal = None
        data_extraction_schema = run_request.data_extraction_schema
        navigation_goal = run_request.prompt
        navigation_payload = None
        try:
            task_generation = await task_v1_service.generate_task(
                user_prompt=run_request.prompt,
                organization=current_org,
            )
        except Exception:
            if not url:
                raise
            # Navigation can still proceed from the caller's url/prompt; fall
            # back to the prompt as the extraction goal rather than failing a
            # run that previously did not depend on task generation.
            LOG.warning("Task generation failed for run with url; using prompt as extraction goal", exc_info=True)
            data_extraction_goal = run_request.prompt
        else:
            url = url or task_generation.url
            if not run_request.url:
                navigation_goal = task_generation.navigation_goal or run_request.prompt
                navigation_payload = task_generation.navigation_payload
            if run_request.engine in CUA_ENGINES:
                navigation_goal = run_request.prompt
            data_extraction_goal = task_generation.data_extraction_goal
            data_extraction_schema = data_extraction_schema or task_generation.extracted_information_schema

        task_v1_request = TaskRequest(
            title=run_request.title,
            url=url,
            navigation_goal=navigation_goal,
            navigation_payload=navigation_payload,
            data_extraction_goal=data_extraction_goal,
            extracted_information_schema=data_extraction_schema,
            error_code_mapping=run_request.error_code_mapping,
            proxy_location=run_request.proxy_location,
            browser_session_id=run_request.browser_session_id,
            webhook_callback_url=run_request.webhook_url,
            totp_verification_url=run_request.totp_url,
            totp_identifier=run_request.totp_identifier,
            otp_request_id=run_request.otp_request_id,
            include_action_history_in_verification=run_request.include_action_history_in_verification,
            model=run_request.model,
            max_screenshot_scrolls=run_request.max_screenshot_scrolls,
            extra_http_headers=run_request.extra_http_headers,
            cdp_connect_headers=run_request.cdp_connect_headers,
            browser_address=run_request.browser_address,
        )
        try:
            task_v1_response, resolved_engine = await task_v1_service.run_task(
                task=task_v1_request,
                organization=current_org,
                engine=run_request.engine,
                ab_routing_eligible=not forced_to_v1,
                x_max_steps_override=run_request.max_steps,
                x_api_key=x_api_key,
                request=request,
                background_tasks=background_tasks,
                file_ids=run_request.file_ids,
            )
        except task_v1_service.InvalidTaskV1ModelError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if settings.OTEL_ENABLED:
            span = trace.get_current_span()
            if span and task_v1_response.task_id:
                span.set_attribute("task_id", task_v1_response.task_id)
        # Report the run_type that will actually execute: the A/B hook may reroute a default
        # request to v3, so derive from the resolved engine, not the original request engine.
        run_type = RunType.task_v1
        if resolved_engine == RunEngine.openai_cua:
            run_type = RunType.openai_cua
        elif resolved_engine == RunEngine.anthropic_cua:
            run_type = RunType.anthropic_cua
        elif resolved_engine == RunEngine.ui_tars:
            run_type = RunType.ui_tars
        elif resolved_engine == RunEngine.skyvern_v3:
            run_type = RunType.task_v3
        _schedule_task_run_created(
            background_tasks,
            organization_id=current_org.organization_id,
            run_id=task_v1_response.task_id,
            run_type=run_type,
            caller_type=caller.caller_type,
        )
        # build the task run response
        response = TaskRunResponse(
            run_id=task_v1_response.task_id,
            run_type=run_type,
            status=str(task_v1_response.status),
            output=task_v1_response.extracted_information,
            failure_reason=task_v1_response.failure_reason,
            created_at=task_v1_response.created_at,
            modified_at=task_v1_response.modified_at,
            app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{task_v1_response.task_id}",
            run_request=TaskRunRequest(
                engine=run_request.engine,
                prompt=task_v1_response.navigation_goal,
                url=task_v1_response.url,
                webhook_url=task_v1_response.webhook_callback_url,
                totp_identifier=task_v1_response.totp_identifier,
                totp_url=task_v1_response.totp_verification_url,
                otp_request_id=run_request.otp_request_id,
                proxy_location=task_v1_response.proxy_location,
                max_steps=task_v1_response.max_steps_per_run,
                data_extraction_schema=task_v1_response.extracted_information_schema,
                error_code_mapping=task_v1_response.error_code_mapping,
                browser_session_id=run_request.browser_session_id,
                start_fresh_browser=run_request.start_fresh_browser,
                max_screenshot_scrolls=run_request.max_screenshot_scrolls,
                file_ids=run_request.file_ids,
            ),
        )
        await _redact_browser_session_addresses([response], current_org.organization_id)
        return response
    if run_request.engine == RunEngine.skyvern_v2:
        # create task v2
        v2_trigger_type = workflow_run_trigger_type_from_user_agent(x_user_agent)
        try:
            task_v2 = await task_v2_service.initialize_task_v2(
                organization=current_org,
                user_prompt=run_request.prompt,
                user_url=run_request.url,
                totp_identifier=run_request.totp_identifier,
                totp_verification_url=run_request.totp_url,
                otp_request_id=run_request.otp_request_id,
                webhook_callback_url=run_request.webhook_url,
                proxy_location=run_request.proxy_location,
                trigger_type=v2_trigger_type,
                publish_workflow=run_request.publish_workflow,
                extracted_information_schema=run_request.data_extraction_schema,
                error_code_mapping=run_request.error_code_mapping,
                create_task_run=True,
                model=run_request.model,
                max_screenshot_scrolling_times=run_request.max_screenshot_scrolls,
                extra_http_headers=run_request.extra_http_headers,
                cdp_connect_headers=run_request.cdp_connect_headers,
                browser_session_id=run_request.browser_session_id,
                browser_profile_id=run_request.browser_profile_id,
                start_fresh_browser=run_request.start_fresh_browser,
                browser_address=run_request.browser_address,
                run_with=run_request.run_with,
                created_by=user_id,
            )
        except task_v2_service.InvalidTaskV2ModelError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except OTPRequestAlreadyBoundError as e:
            raise HTTPException(status_code=409, detail="otp_request_id is already bound to another run") from e
        except MissingBrowserAddressError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except LLMProviderError:
            LOG.error("LLM failure to initialize task v2", exc_info=True)
            raise HTTPException(
                status_code=500, detail="Skyvern LLM failure to initialize task v2. Please try again later."
            )
        if settings.OTEL_ENABLED:
            span = trace.get_current_span()
            if span:
                if task_v2.observer_cruise_id:
                    span.set_attribute("task_v2_id", task_v2.observer_cruise_id)
                if task_v2.workflow_run_id:
                    span.set_attribute("workflow_run_id", task_v2.workflow_run_id)
        # A task v2 executes as a workflow run, and it is the workflow run's teardown that
        # deletes attachments, so bind to that id rather than the task v2 id this endpoint
        # returns as run_id. Done before dispatch so the run cannot finish before it is bound.
        try:
            if task_v2.workflow_run_id:
                await uploaded_file_service.attach_files_to_run(
                    file_ids=run_request.file_ids or [],
                    organization_id=current_org.organization_id,
                    run_id=task_v2.workflow_run_id,
                )
            await AsyncExecutorFactory.get_executor().execute_task_v2(
                request=request,
                background_tasks=background_tasks,
                organization_id=current_org.organization_id,
                task_v2_id=task_v2.observer_cruise_id,
                max_steps_override=run_request.max_steps,
                browser_session_id=run_request.browser_session_id,
            )
        except (Exception, asyncio.CancelledError):
            await _fail_unclaimed_strict_task_v2(task_v2, current_org.organization_id)
            raise
        refreshed_task_v2 = await app.DATABASE.observer.get_task_v2(
            task_v2_id=task_v2.observer_cruise_id, organization_id=current_org.organization_id
        )
        task_v2 = refreshed_task_v2 if refreshed_task_v2 else task_v2
        _schedule_task_run_created(
            background_tasks,
            organization_id=current_org.organization_id,
            run_id=task_v2.observer_cruise_id,
            run_type=RunType.task_v2,
            caller_type=caller.caller_type,
        )
        response = TaskRunResponse(
            run_id=task_v2.observer_cruise_id,
            run_type=RunType.task_v2,
            status=str(task_v2.status),
            output=task_v2.output,
            failure_reason=None,
            created_at=task_v2.created_at,
            modified_at=task_v2.modified_at,
            app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{task_v2.workflow_run_id}",
            run_request=TaskRunRequest(
                engine=RunEngine.skyvern_v2,
                prompt=task_v2.prompt,
                url=task_v2.url,
                webhook_url=task_v2.webhook_callback_url,
                totp_identifier=task_v2.totp_identifier,
                totp_url=task_v2.totp_verification_url,
                otp_request_id=run_request.otp_request_id,
                proxy_location=task_v2.proxy_location,
                max_steps=run_request.max_steps,
                browser_session_id=run_request.browser_session_id,
                browser_profile_id=run_request.browser_profile_id,
                start_fresh_browser=run_request.start_fresh_browser,
                error_code_mapping=task_v2.error_code_mapping,
                data_extraction_schema=task_v2.extracted_information_schema,
                publish_workflow=run_request.publish_workflow,
                max_screenshot_scrolls=run_request.max_screenshot_scrolls,
                file_ids=run_request.file_ids,
            ),
        )
        await _redact_browser_session_addresses([response], current_org.organization_id)
        return response
    LOG.error("Invalid agent engine", engine=run_request.engine, organization_id=current_org.organization_id)
    raise HTTPException(status_code=400, detail=f"Invalid agent engine: {run_request.engine}")


def _workflow_run_request_to_legacy_request(workflow_run_request: WorkflowRunRequest) -> WorkflowRequestBody:
    return WorkflowRequestBody(
        data=workflow_run_request.parameters,
        # WorkflowRunRequest.proxy_location carries a RESIDENTIAL default, so forwarding it verbatim
        # would hand setup_workflow_run a non-null value for every caller that omitted the field and
        # suppress the workflow-level inheritance the other trigger paths get. Null means "omitted"
        # on the legacy body, so an unsupplied field has to arrive as null.
        proxy_location=(
            workflow_run_request.proxy_location if "proxy_location" in workflow_run_request.model_fields_set else None
        ),
        webhook_callback_url=workflow_run_request.webhook_url,
        totp_identifier=workflow_run_request.totp_identifier,
        totp_verification_url=workflow_run_request.totp_url,
        otp_request_id=workflow_run_request.otp_request_id,
        browser_session_id=workflow_run_request.browser_session_id,
        browser_profile_id=workflow_run_request.browser_profile_id,
        start_fresh_browser=workflow_run_request.start_fresh_browser,
        reuse_browser_session=workflow_run_request.reuse_browser_session,
        max_screenshot_scrolls=workflow_run_request.max_screenshot_scrolls,
        max_elapsed_time_minutes=workflow_run_request.max_elapsed_time_minutes,
        extra_http_headers=workflow_run_request.extra_http_headers,
        cdp_connect_headers=workflow_run_request.cdp_connect_headers,
        browser_address=workflow_run_request.browser_address,
        run_with=workflow_run_request.run_with,
        browser_type=read_browser_type(workflow_run_request),
        ai_fallback=workflow_run_request.ai_fallback,
        run_metadata=workflow_run_request.run_metadata,
    )


def _tag_write_context_from_caller(caller: org_auth_service.CallerContext) -> TagWriteContext:
    return TagWriteContext(
        caller_id=caller.caller_id,
        source=TagSource.MANUAL,
        caller_type=caller.caller_type,
    )


def _hydrate_run_request_for_response(
    run_request: WorkflowRunRequest, workflow_run: WorkflowRun, workflow: Workflow | None
) -> WorkflowRunRequest:
    """Echo the effective persisted values on the create response without mutating the caller's request.

    A run that omits browser_type inherits the workflow's engine (resolved onto workflow_run at
    persistence), so the returned request must report that engine rather than the request's omitted
    null; the title is hydrated from the workflow when one exists. A run that omits proxy_location
    inherits the workflow's region the same way, so the persisted value is echoed over the request's
    RESIDENTIAL default whenever one was resolved.
    """
    updates: dict[str, ProxyLocationInput | str | dict[str, Any] | None] = {
        "browser_type": read_browser_type(workflow_run)
    }
    if workflow_run.proxy_location is not None:
        updates["proxy_location"] = workflow_run.proxy_location
    if workflow is not None:
        updates["title"] = workflow.title
    if workflow is not None and run_request.parameters:
        secret_keys = {
            parameter.key
            for parameter in workflow.workflow_definition.parameters
            if is_secret_input_parameter(parameter)
        }
        if secret_keys & set(run_request.parameters):
            updates["parameters"] = {
                key: REDACTED_SECRET_PLACEHOLDER if key in secret_keys and value not in (None, "") else value
                for key, value in run_request.parameters.items()
            }
    return run_request.model_copy(update=updates)


@base_router.post(
    "/run/agents",
    tags=["Runs"],
    openapi_extra={
        "x-fern-sdk-method-name": "run_workflow",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": RUN_WORKFLOW_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": RUN_WORKFLOW_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Run an agent",
    summary="Run an agent",
    responses={
        200: {"description": "Successfully ran agent"},
        400: {"description": "Invalid agent run request"},
        503: OPENAPI_SHED_RESPONSE,
    },
)
@base_router.post("/run/agents/", include_in_schema=False)
@base_router.post("/otp-bound/run/agents", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
@base_router.post("/otp-bound/run/agents/", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
# Backwards-compatible aliases: an agent is a workflow. These keep responding but are hidden from the
# public schema in favor of /run/agents.
@base_router.post("/run/workflows", include_in_schema=False)
@base_router.post("/run/workflows/", include_in_schema=False)
async def run_workflow(
    request: Request,
    background_tasks: BackgroundTasks,
    workflow_run_request: WorkflowRunRequest,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    template: bool = Query(False),
    x_api_key: Annotated[str | None, Header()] = None,
    x_max_steps_override: Annotated[int | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> WorkflowRunResponse:
    def create(workflow_run_id: str | None = None) -> Awaitable[WorkflowRunResponse]:
        return start_workflow_run(
            request,
            background_tasks,
            workflow_run_request,
            caller,
            user_id,
            template=template,
            x_api_key=x_api_key,
            x_max_steps_override=x_max_steps_override,
            x_user_agent=x_user_agent,
            workflow_run_id=workflow_run_id,
        )

    if workflow_run_request.desktop_machine_id is not None:
        return await app.AGENT_FUNCTION.start_desktop_targeted_workflow_run(
            organization_id=caller.organization.organization_id,
            desktop_machine_id=workflow_run_request.desktop_machine_id,
            workflow_run_request=workflow_run_request,
            create=create,
        )
    return await create()


async def start_workflow_run(
    request: Request,
    background_tasks: BackgroundTasks,
    workflow_run_request: WorkflowRunRequest,
    caller: org_auth_service.CallerContext,
    user_id: str | None,
    *,
    template: bool = False,
    x_api_key: str | None = None,
    x_max_steps_override: int | None = None,
    x_user_agent: str | None = None,
    workflow_run_id: str | None = None,
) -> WorkflowRunResponse:
    """Admit and create a workflow run; a caller-chosen workflow_run_id creates the run under that id."""
    if workflow_run_request.desktop_machine_id is not None and workflow_run_id is None:
        # Only a start that bound the run id to the machine first may carry a target; any other would run hosted.
        raise HTTPException(status_code=400, detail="desktop_machine_id is not accepted here.")
    _require_unambiguous_otp_admission(request, workflow_run_request.otp_request_id)
    _require_strict_local_browser_inputs(workflow_run_request, workflow_run_request.otp_request_id)
    if workflow_run_request.webhook_url:
        workflow_run_request.webhook_url = validate_webhook_url(workflow_run_request.webhook_url)
    analytics.capture("skyvern-oss-run-workflow")
    current_org = caller.organization
    await PermissionCheckerFactory.get_instance().check(
        current_org, browser_session_id=workflow_run_request.browser_session_id
    )
    await app.RATE_LIMITER.rate_limit_submit_run(current_org.organization_id)
    await _assert_files_attachable(workflow_run_request.file_ids, current_org.organization_id)
    workflow_id = workflow_run_request.workflow_id
    context = skyvern_context.ensure_context()
    request_id = context.request_id
    legacy_workflow_request = _workflow_run_request_to_legacy_request(workflow_run_request)

    trigger_type = workflow_run_trigger_type_from_user_agent(x_user_agent)
    # The slot covers every database read after dispatch too: a checkout timeout there would answer 500 for
    # a run that is already queued, and the client's retry would start it twice.
    async with run_submission_slot(current_org.organization_id):
        try:
            workflow_run, owned_workflow = await workflow_service.run_workflow_returning_owned_workflow(
                workflow_id=workflow_id,
                organization=current_org,
                workflow_request=legacy_workflow_request,
                template=template,
                version=None,
                max_steps=x_max_steps_override,
                api_key=x_api_key,
                request_id=request_id,
                request=request,
                background_tasks=background_tasks,
                trigger_type=trigger_type,
                tag_write_context=_tag_write_context_from_caller(caller),
                created_by=user_id,
                refuse_unusable_parameters_before_create=True,
                workflow_run_id=workflow_run_id,
            )
        except MissingBrowserAddressError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except OTPRequestAlreadyBoundError as e:
            raise HTTPException(status_code=409, detail="otp_request_id is already bound to another run") from e
        await uploaded_file_service.attach_files_to_run(
            file_ids=workflow_run_request.file_ids or [],
            organization_id=current_org.organization_id,
            run_id=workflow_run.workflow_run_id,
        )
        background_tasks.add_task(
            app.AGENT_FUNCTION.on_run_created,
            organization_id=current_org.organization_id,
            run_id=workflow_run.workflow_run_id,
            run_type=RunType.workflow_run,
            caller_type=caller.caller_type,
        )

        if settings.OTEL_ENABLED:
            span = trace.get_current_span()
            if span:
                if workflow_run.workflow_run_id:
                    span.set_attribute("workflow_run_id", workflow_run.workflow_run_id)
                if workflow_run.workflow_id:
                    span.set_attribute("workflow_id", workflow_run.workflow_id)

    # Hydrate the returned request from the persisted run: the workflow title when the caller's org owns the
    # workflow, and the effective browser_type, so a run that omitted browser_type reports the inherited
    # engine instead of the request's null.
    workflow_run_request_hydrated = _hydrate_run_request_for_response(
        workflow_run_request, workflow_run, owned_workflow
    )

    response = WorkflowRunResponse(
        run_id=workflow_run.workflow_run_id,
        run_type=RunType.workflow_run,
        status=str(workflow_run.status_for_reads),
        output=None,
        failure_reason=workflow_run.failure_reason,
        created_at=workflow_run.created_at,
        modified_at=workflow_run.modified_at,
        run_request=workflow_run_request_hydrated,
        downloaded_files=None,
        recording_url=None,
        app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{workflow_run.workflow_run_id}",
        browser_session_id=workflow_run.browser_session_id,
        browser_profile_id=workflow_run.browser_profile_id,
        browser_seed_source=workflow_run.browser_seed_source,
        browser_settings_receipt=workflow_run.browser_settings_receipt,
        run_with=workflow_run.run_with,
        ai_fallback=workflow_run.ai_fallback,
    )
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


@base_router.get(
    "/runs/{run_id}",
    tags=["Runs"],
    response_model=RunResponse,
    description="Get run information (task run, workflow run)",
    summary="Get run info by id",
    openapi_extra={
        "x-fern-sdk-method-name": "get_run",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": GET_RUN_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": GET_RUN_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    responses={
        200: {"description": "Successfully got run"},
        404: {"description": "Run not found"},
    },
)
@base_router.get(
    "/runs/{run_id}/",
    response_model=RunResponse,
    include_in_schema=False,
)
async def get_run(
    run_id: str = Path(
        ..., description="The id of the task run or the workflow run.", examples=["tsk_123", "tsk_v2_123", "wr_123"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> RunResponse:
    with (
        browser_session_artifact_read(get_request_principal()),
        capture_run_status_links(splits_large_outputs=True) as captured,
    ):
        run_response = await run_service.get_run_response_coalesced(
            run_id,
            organization_id=current_org.organization_id,
            cap_output_values=caps_run_response_values(x_user_agent),
        )
    if not run_response:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Task run not found {run_id}",
        )
    # Coalesced callers share the source response, so isolate the one field the redactor writes.
    run_request = run_response.run_request
    isolated_run_request = run_request.model_copy() if run_request is not None else None
    run_response = run_response.model_copy(update={"run_request": isolated_run_request})
    await _redact_browser_session_addresses([run_response], current_org.organization_id)
    note_returned_run_status_links(run_response, captured)
    if captured.large_outputs is not None:
        return captured.large_outputs.response(run_response)  # type: ignore[return-value]
    return run_response


@base_router.post(
    "/runs/{run_id}/cancel",
    tags=["Runs"],
    openapi_extra={
        "x-fern-sdk-method-name": "cancel_run",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": CANCEL_RUN_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": CANCEL_RUN_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Cancel a run (task or workflow)",
    summary="Cancel a run by id",
)
@base_router.post("/runs/{run_id}/cancel/", include_in_schema=False)
async def cancel_run(
    run_id: str = Path(..., description="The id of the task run or the workflow run to cancel."),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    analytics.capture("skyvern-oss-agent-cancel-run")

    completion = asyncio.create_task(
        run_service.cancel_run(
            run_id,
            organization_id=current_org.organization_id,
            api_key=x_api_key,
            audit_actor=get_request_principal(),
        )
    )
    try:
        await asyncio.shield(completion)
    except asyncio.CancelledError:
        await asyncio.shield(completion)
        raise


@base_router.post(
    "/runs/cancel",
    tags=["Runs"],
    openapi_extra={
        "x-fern-sdk-method-name": "bulk_cancel_runs",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": BULK_CANCEL_RUNS_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": BULK_CANCEL_RUNS_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Cancel multiple runs (tasks or workflows) in a single request",
    summary="Bulk cancel runs",
)
@base_router.post("/runs/cancel/", include_in_schema=False)
async def bulk_cancel_runs(
    data: BulkCancelRunsRequest = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> BulkCancelRunsResponse:
    analytics.capture("skyvern-oss-agent-bulk-cancel-runs")
    await app.AGENT_FUNCTION.enforce_folder_access_for_runs(
        get_request_principal(), "workflow_run.cancel", data.run_ids
    )

    async def _cancel_runs() -> BulkCancelRunsResponse:
        result, _ = await run_service.bulk_cancel_runs_with_types(
            data.run_ids,
            organization_id=current_org.organization_id,
            api_key=x_api_key,
            audit_actor=get_request_principal(),
        )
        return result

    completion = asyncio.create_task(_cancel_runs())
    try:
        return await asyncio.shield(completion)
    except asyncio.CancelledError:
        await asyncio.shield(completion)
        raise


def _ensure_workflow_yaml_mapping(parsed: Any) -> dict[str, Any]:
    # YAML parses a bare word, number, list or empty body to a non-dict, which the sanitizer cannot copy.
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=422,
            detail="Invalid workflow definition. The YAML must be a mapping with a title and a workflow_definition.",
        )
    return parsed


def _sanitize_workflow_yaml_mapping(parsed: Any) -> dict[str, Any]:
    parsed = _ensure_workflow_yaml_mapping(parsed)
    ensure_workflow_validation_limits(parsed)
    return sanitize_workflow_yaml_with_references(parsed)


def _ensure_workflow_request_limits(definition: WorkflowCreateYAMLRequest) -> None:
    ensure_workflow_validation_limits({"workflow_definition": {"blocks": definition.workflow_definition.blocks}})
    for source in (definition.browser_profile_key, definition.sequential_key):
        if source:
            validate_identity_template_source(source)


@legacy_base_router.post(
    "/workflows",
    openapi_extra={
        "requestBody": {
            "content": {"application/x-yaml": {"schema": WorkflowCreateYAMLRequest.model_json_schema()}},
            "required": True,
        },
        "x-fern-sdk-method-name": "create_workflow",
    },
    response_model=Workflow,
    tags=["agent"],
)
@legacy_base_router.post(
    "/workflows/",
    openapi_extra={
        "requestBody": {
            "content": {"application/x-yaml": {"schema": WorkflowCreateYAMLRequest.model_json_schema()}},
            "required": True,
        },
    },
    response_model=Workflow,
    include_in_schema=False,
)
async def create_workflow_legacy(
    request: Request,
    folder_id: str | None = Query(None, description="Optional folder ID to assign the workflow to"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Workflow:
    analytics.capture("skyvern-oss-agent-workflow-create-legacy")
    raw_yaml = await request.body()
    try:
        workflow_yaml = safe_load_workflow_definition_no_dates(raw_yaml)
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=422, detail=format_yaml_error(exc))

    # Auto-sanitize block labels and update references for imports
    try:
        workflow_yaml = _sanitize_workflow_yaml_mapping(workflow_yaml)
    except (WorkflowDefinitionLimitError, WorkflowValidationTooComplex) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        workflow_create_request = WorkflowCreateYAMLRequest.model_validate(workflow_yaml)
        _ensure_workflow_request_limits(workflow_create_request)
        # Override folder_id if provided as query parameter
        if folder_id is not None:
            workflow_create_request.folder_id = folder_id
        if workflow_create_request.folder_id:
            await _require_folder_in_org(workflow_create_request.folder_id, current_org.organization_id)
            await _enforce_folder_access("workflow.create", {"folder_id": workflow_create_request.folder_id})
        await _authorize_definition_references(workflow_create_request)
        workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
            organization=current_org,
            request=workflow_create_request,
            created_by=user_id,
            edited_by=user_id,
            build_source=workflow_build_source_from_user_agent(x_user_agent),
            return_write_result=True,
        )
        if changed_fields:
            await app.AGENT_FUNCTION.record_audit_event(
                get_request_principal(),
                AuditEvent(
                    organization_id=current_org.organization_id,
                    action="workflow.create",
                    resource_type="workflow",
                    resource_id=workflow.workflow_permanent_id,
                    changed_fields=changed_fields,
                    related_resource_ids=(workflow_create_request.folder_id,)
                    if workflow_create_request.folder_id
                    else (),
                ),
            )
        return await _with_code_block_warnings(mask_workflow_for_api(workflow), current_org.organization_id)
    except WorkflowDefinitionValidationException as e:
        raise e
    except (WorkflowDefinitionLimitError, WorkflowValidationTooComplex) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (HTTPException, SkyvernHTTPException, ValidationError) as e:
        raise e
    except Exception as e:
        LOG.error("Failed to create workflow", exc_info=True, organization_id=current_org.organization_id)
        raise FailedToCreateWorkflow("An unexpected error occurred") from e


IDEMPOTENCY_KEY_MAX_BYTES = 255
IDEMPOTENCY_KEY_CONTRACT = f"Idempotency-Key must contain 1 to {IDEMPOTENCY_KEY_MAX_BYTES} visible ASCII bytes."
IDEMPOTENCY_KEY_HEADER_DESCRIPTION = (
    "Makes the create safe to retry: a repeat request with the same key returns the agent the first request "
    f"created instead of creating another. Must contain 1 to {IDEMPOTENCY_KEY_MAX_BYTES} visible ASCII bytes. "
    "When this header is sent, the returned `workflow_permanent_id` is derived from the key: `wpid_` followed by "
    "64 hexadecimal characters, instead of the usual `wpid_` followed by digits. The ID is permanent and works "
    "like any other agent ID. Omit the header to get the usual format."
)
MAX_WORKFLOW_VALIDATION_DRAFT_BYTES = 100_000


async def _with_code_block_warnings(workflow: Workflow, organization_id: str) -> Workflow:
    warnings = await code_block_warnings(workflow.workflow_definition.blocks, organization_id=organization_id)
    return add_save_notices(workflow, warnings)


def _reject_json_constant(constant: str) -> float:
    raise ValueError(f"{constant} is not valid JSON")


def _load_strict_json(body: bytes) -> Any:
    data = json.loads(body, parse_constant=_reject_json_constant)
    # Rejects what orjson rejected: numbers that overflow to infinity and unpaired surrogates.
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data


async def _validate_workflow_draft(request: Request, organization_id: str | None = None) -> WorkflowValidationResult:
    body = await request.body()
    if len(body) > MAX_WORKFLOW_VALIDATION_DRAFT_BYTES:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Workflow validation drafts must be at most {MAX_WORKFLOW_VALIDATION_DRAFT_BYTES} bytes.",
        )
    try:
        data = await asyncio.to_thread(_load_strict_json, body)
        if not isinstance(data, dict):
            raise ValueError("Workflow validation requires a JSON object.")
        ensure_workflow_validation_limits(data)
        result = await asyncio.to_thread(validate_workflow_definition, data)
        definition = data.get("workflow_definition")
        blocks = definition.get("blocks") if isinstance(definition, dict) else None
        return with_code_block_warnings(result, await code_block_warnings(blocks, organization_id=organization_id))
    except WorkflowValidationTooComplex as exc:
        return WorkflowValidationResult(
            valid=False,
            problems=[
                WorkflowProblem(
                    path="workflow_definition",
                    code="validation_limit",
                    message=str(exc),
                )
            ],
        )
    except (RecursionError, ValueError) as exc:
        return WorkflowValidationResult(
            valid=False,
            problems=[WorkflowProblem(path="body", code="invalid_draft", message=str(exc))],
        )


@legacy_base_router.post("/workflows/validate", include_in_schema=False)
@base_router.post(
    "/workflows/validate",
    include_in_schema=False,
)
@base_router.post(
    "/agents/validate",
    include_in_schema=False,
)
async def validate_workflow(
    request: Request,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> WorkflowValidationResult:
    return await _validate_workflow_draft(request, current_org.organization_id)


@legacy_base_router.post("/workflows/validate/", include_in_schema=False)
@base_router.post("/workflows/validate/", include_in_schema=False)
@base_router.post("/agents/validate/", include_in_schema=False)
async def validate_workflow_trailing_slash(
    request: Request,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> WorkflowValidationResult:
    return await _validate_workflow_draft(request, current_org.organization_id)


@legacy_base_router.post("/workflows/{workflow_permanent_id}/validate", include_in_schema=False)
@base_router.post(
    "/workflows/{workflow_permanent_id}/validate",
    include_in_schema=False,
)
@base_router.post(
    "/agents/{workflow_permanent_id}/validate",
    include_in_schema=False,
)
async def validate_saved_workflow(
    workflow_permanent_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> WorkflowValidationResult:
    await _enforce_folder_access("workflow.read", {"workflow_permanent_id": workflow_permanent_id})
    workflow = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=current_org.organization_id,
    )
    try:
        result = await asyncio.to_thread(validate_stored_workflow, workflow)
        return with_code_block_warnings(
            result,
            await code_block_warnings(workflow.workflow_definition.blocks, organization_id=current_org.organization_id),
        )
    except WorkflowValidationTooComplex as exc:
        raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except RecursionError as exc:
        return WorkflowValidationResult(
            valid=False,
            problems=[WorkflowProblem(path="body", code="invalid_draft", message=str(exc))],
        )


@legacy_base_router.post("/workflows/{workflow_permanent_id}/validate/", include_in_schema=False)
@base_router.post("/workflows/{workflow_permanent_id}/validate/", include_in_schema=False)
@base_router.post("/agents/{workflow_permanent_id}/validate/", include_in_schema=False)
async def validate_saved_workflow_trailing_slash(
    workflow_permanent_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> WorkflowValidationResult:
    return await validate_saved_workflow(workflow_permanent_id, current_org)


def validate_idempotency_key(
    value: Annotated[
        str | None,
        Header(alias="Idempotency-Key", description=IDEMPOTENCY_KEY_HEADER_DESCRIPTION),
    ] = None,
) -> str | None:
    # Visible ASCII encodes one byte per character, so the character count is the byte count.
    if value is None:
        return None
    if not 1 <= len(value) <= IDEMPOTENCY_KEY_MAX_BYTES or not all("\x21" <= char <= "\x7e" for char in value):
        raise HTTPException(status_code=422, detail=IDEMPOTENCY_KEY_CONTRACT)
    return value


# The only way to read the header: a route cannot take the key without the bound check.
# Depends() resolves only inside the request cycle — calling create_workflow directly in-process
# bypasses this entirely. No such caller exists outside tests/; keep it that way.
IdempotencyKey = Annotated[str | None, Depends(validate_idempotency_key)]


@base_router.post(
    "/agents",
    response_model=Workflow,
    tags=["Agents"],
    openapi_extra={
        "x-fern-sdk-method-name": "create_workflow",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "curl", "code": CREATE_WORKFLOW_CODE_SAMPLE_CURL},
                    {"sdk": "python", "code": CREATE_WORKFLOW_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": CREATE_WORKFLOW_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Create a new agent",
    summary="Create a new agent",
    responses={
        200: {"description": "Successfully created agent"},
        409: {"description": "A create with this idempotency key is still in progress"},
        422: {"description": "Invalid agent definition"},
    },
)
@base_router.post("/agents/", response_model=Workflow, include_in_schema=False)
# Backwards-compatible aliases: an agent is a workflow. Hidden from schema in favor of /agents.
@base_router.post("/workflows", response_model=Workflow, include_in_schema=False)
@base_router.post("/workflows/", response_model=Workflow, include_in_schema=False)
async def create_workflow(
    data: WorkflowRequest,
    folder_id: str | None = Query(None, description="Optional folder ID to assign the workflow to"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    idempotency_key: IdempotencyKey = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Workflow:
    analytics.capture("skyvern-oss-agent-workflow-create")
    build_source = workflow_build_source_from_user_agent(x_user_agent)
    try:
        if data.yaml_definition:
            workflow_json_from_yaml = safe_load_workflow_definition_no_dates(data.yaml_definition)
            # Auto-sanitize block labels and update references for imports
            workflow_json_from_yaml = _sanitize_workflow_yaml_mapping(workflow_json_from_yaml)
            workflow_definition = WorkflowCreateYAMLRequest.model_validate(workflow_json_from_yaml)
        elif data.json_definition:
            workflow_definition = data.json_definition
        else:
            raise HTTPException(
                status_code=422,
                detail="Invalid workflow definition. Workflow should be provided in either yaml or json format.",
            )
        _ensure_workflow_request_limits(workflow_definition)
        # Override folder_id if provided as query parameter
        if folder_id is not None:
            workflow_definition.folder_id = folder_id
        if workflow_definition.folder_id:
            await _require_folder_in_org(workflow_definition.folder_id, current_org.organization_id)
            await _enforce_folder_access("workflow.create", {"folder_id": workflow_definition.folder_id})
        await _authorize_definition_references(workflow_definition)
        if idempotency_key is not None:
            digest = calculate_sha256(f"create_workflow\0{current_org.organization_id}\0{idempotency_key}")
            workflow_permanent_id = f"wpid_{digest}"
            try:
                existing = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
                    workflow_permanent_id=workflow_permanent_id,
                    organization_id=current_org.organization_id,
                    version=1,
                    filter_deleted=False,
                )
            except WorkflowNotFound:
                pass
            else:
                # Idempotency keys are org-scoped, so a replay must not hand back a workflow from a hidden folder.
                await _enforce_folder_access("workflow.read", {"workflow_permanent_id": workflow_permanent_id})
                return await _with_code_block_warnings(mask_workflow_for_api(existing), current_org.organization_id)
            resolved_title = await app.WORKFLOW_SERVICE.resolve_workflow_creation_title(
                current_org.organization_id,
                workflow_definition,
            )
            workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=current_org,
                request=workflow_definition,
                new_workflow_permanent_id=workflow_permanent_id,
                created_by=user_id,
                edited_by=user_id,
                build_source=build_source,
                resolved_title=resolved_title,
                return_write_result=True,
            )
        else:
            workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=current_org,
                request=workflow_definition,
                created_by=user_id,
                edited_by=user_id,
                build_source=build_source,
                return_write_result=True,
            )
        if changed_fields:
            await app.AGENT_FUNCTION.record_audit_event(
                get_request_principal(),
                AuditEvent(
                    organization_id=current_org.organization_id,
                    action="workflow.create",
                    resource_type="workflow",
                    resource_id=workflow.workflow_permanent_id,
                    changed_fields=changed_fields,
                    related_resource_ids=(workflow_definition.folder_id,) if workflow_definition.folder_id else (),
                ),
            )
        return await _with_code_block_warnings(mask_workflow_for_api(workflow), current_org.organization_id)
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=422, detail=format_yaml_error(exc))
    except (WorkflowDefinitionLimitError, WorkflowValidationTooComplex) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkflowCreationLockTimeout as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Workflow creation with this idempotency key is still in progress.",
        ) from exc
    except WorkflowDefinitionValidationException as e:
        raise e
    except (HTTPException, SkyvernHTTPException, ValidationError) as e:
        raise e
    except Exception as e:
        LOG.error("Failed to create workflow", exc_info=True, organization_id=current_org.organization_id)
        raise FailedToCreateWorkflow("An unexpected error occurred") from e


@base_router.post(
    "/workflows/create-from-prompt",
    include_in_schema=False,
)
async def create_workflow_from_prompt(
    raw_request: Request,
    organization: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_max_iterations_override: Annotated[int | str | None, Header()] = None,
    x_max_steps_override: Annotated[int | str | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> dict[str, Any]:
    try:
        body = await raw_request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Request body must be a JSON object")
    if "task_version" not in body:
        LOG.info("task_version not provided in request, defaulting to v1", organization_id=organization.organization_id)
        body["task_version"] = "v1"
    try:
        data = _create_from_prompt_adapter.validate_python(body)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors())
    task_version = data.task_version
    request = data.request

    if x_max_iterations_override or x_max_steps_override:
        LOG.info(
            "Overriding max steps for workflow-from-prompt",
            max_iterations_override=x_max_iterations_override,
            max_steps_override=x_max_steps_override,
        )
    await PermissionCheckerFactory.get_instance().check(organization, browser_session_id=request.browser_session_id)
    if task_version == "v2":
        legacy_disabled, choice_disabled = await engine_flags(organization.organization_id)
        if legacy_disabled or choice_disabled:
            raise SkyvernHTTPException(
                "task_version v2 builds a task_v2 block, which this organization can no longer pick, so use "
                "task_version v1.",
                status_code=http_status.HTTP_400_BAD_REQUEST,
                error_code=LEGACY_ENGINE_DISABLED_ERROR_CODE if legacy_disabled else ENGINE_CHOICE_DISABLED_ERROR_CODE,
            )

    if isinstance(x_max_iterations_override, str):
        try:
            x_max_iterations_override = int(x_max_iterations_override)
        except ValueError:
            x_max_iterations_override = None

    if isinstance(x_max_steps_override, str):
        try:
            x_max_steps_override = int(x_max_steps_override)
        except ValueError:
            x_max_steps_override = None

    try:
        workflow = await app.WORKFLOW_SERVICE.create_workflow_from_prompt(
            organization=organization,
            user_prompt=request.user_prompt,
            totp_identifier=request.totp_identifier,
            totp_verification_url=request.totp_verification_url,
            webhook_callback_url=request.webhook_callback_url,
            proxy_location=request.proxy_location,
            max_screenshot_scrolling_times=request.max_screenshot_scrolls,
            extra_http_headers=request.extra_http_headers,
            cdp_connect_headers=request.cdp_connect_headers,
            max_iterations=x_max_iterations_override,
            max_steps=x_max_steps_override,
            status=WorkflowStatus.published if request.publish_workflow else WorkflowStatus.auto_generated,
            run_with=request.run_with,
            ai_fallback=request.ai_fallback if request.ai_fallback is not None else True,
            task_version=task_version,
            extracted_information_schema=request.extracted_information_schema,
            generate_script=bool(request.generate_script),
            actor_user_id=user_id,
            created_via="prompt",
            build_source=workflow_build_source_from_user_agent(x_user_agent),
        )
    except Exception as e:
        LOG.error("Failed to create workflow from prompt", exc_info=True, organization_id=organization.organization_id)
        raise FailedToCreateWorkflow("An unexpected error occurred") from e

    await app.AGENT_FUNCTION.record_audit_event(
        get_request_principal(),
        AuditEvent(
            organization_id=organization.organization_id,
            action="workflow.create",
            resource_type="workflow",
            resource_id=workflow.workflow_permanent_id,
            changed_fields=("user_prompt",),
        ),
    )

    return workflow.model_dump(by_alias=True)


# Depending on the organization makes auth run before any upload bytes are inspected.
async def _validate_upload(
    file: UploadFile, current_org: Organization = Depends(org_auth_service.get_current_org)
) -> UploadFile:
    return await uploaded_file_service.validate_upload(
        file,
        purpose="upload_file",
        organization_id=current_org.organization_id,
        max_size_bytes=app.SETTINGS_MANAGER.MAX_UPLOAD_FILE_SIZE,
    )


async def _validate_pdf_upload(
    file: UploadFile, current_org: Organization = Depends(org_auth_service.get_current_org)
) -> UploadFile:
    return await uploaded_file_service.validate_upload(
        file,
        purpose="import_pdf",
        organization_id=current_org.organization_id,
        max_size_bytes=app.SETTINGS_MANAGER.MAX_UPLOAD_FILE_SIZE,
        allowed=uploaded_file_service.PDF_UPLOAD_EXTENSIONS,
    )


@legacy_base_router.post(
    "/workflows/import-pdf",
    response_model=dict[str, Any],
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "import_workflow_from_pdf",
        "x-fern-examples": [
            {
                "code-samples": [
                    {
                        "sdk": "curl",
                        "code": 'curl -X POST "https://api.skyvern.com/workflows/import-pdf" \\\n  -H "Authorization: Bearer YOUR_API_KEY" \\\n  -F "file=@sop_document.pdf"',
                    }
                ]
            }
        ],
    },
    description="Import a workflow from a PDF containing Standard Operating Procedures",
    summary="Import workflow from PDF",
    responses={
        200: {"description": "Successfully imported workflow from PDF"},
        400: {"description": "Invalid PDF file or no content found"},
        415: {"description": "File content is not a PDF"},
        422: {"description": "Failed to convert SOP to workflow"},
        500: {"description": "Internal server error during processing"},
    },
)
@legacy_base_router.post(
    "/workflows/import-pdf/",
    response_model=dict[str, Any],
    include_in_schema=False,
)
async def import_workflow_from_pdf(
    background_tasks: BackgroundTasks,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    file: UploadFile = Depends(_validate_pdf_upload),
    folder_id: str | None = Query(None, description="Optional folder ID to assign the imported workflow to"),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> dict[str, Any]:
    """Import a workflow from a PDF file containing Standard Operating Procedures."""
    analytics.capture("skyvern-oss-workflow-import-pdf")
    # Notes go into the import only for people the server finds on the Doc editor; a client-sent field is ignored.
    doc_editor_enabled = await app.AGENT_FUNCTION.workflow_doc_editor_enabled(current_org.organization_id, user_id)
    build_source = workflow_build_source_from_user_agent(x_user_agent)

    # Read file and validate early (before creating import record)
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    if folder_id:
        await _require_folder_in_org(folder_id, current_org.organization_id)
        await _enforce_folder_access("workflow.create", {"folder_id": folder_id})

    try:
        file_contents = await file.read()
        file_name = file.filename
    finally:
        # Release underlying SpooledTemporaryFile ASAP
        await file.close()

    # Extract text in executor to avoid blocking event loop (1-2 seconds)
    try:
        sop_text = await asyncio.to_thread(
            pdf_import_service.extract_text_from_pdf,
            file_contents,
            file_name,
        )
    except HTTPException:
        # Re-raise validation errors immediately
        raise

    # Validation passed! Create empty workflow v1 with status='importing'
    empty_workflow = await app.DATABASE.workflows.create_workflow(
        title=f"Importing {file_name}",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=current_org.organization_id,
        status=WorkflowStatus.importing,
        mask_secrets=NEW_WORKFLOW_MASK_SECRETS,
        folder_id=folder_id,
        created_by=user_id,
        edited_by=user_id,
        build_source=build_source,
    )
    await app.AGENT_FUNCTION.record_audit_event(
        get_request_principal(),
        AuditEvent(
            organization_id=current_org.organization_id,
            action="workflow.create",
            resource_type="workflow",
            resource_id=empty_workflow.workflow_permanent_id,
            changed_fields=("pdf_import",),
            related_resource_ids=(folder_id,) if folder_id else (),
        ),
    )

    # The background save runs after the request, so it checks references as the requester.
    principal = get_request_principal()

    # Process PDF import in background (LLM call is the slow part)
    async def process_pdf_import() -> None:
        try:
            # Create workflow from extracted text (LLM processing)
            result = await pdf_import_service.create_workflow_from_sop_text(
                sop_text, current_org, doc_editor_enabled=doc_editor_enabled
            )
            imported = WorkflowCreateYAMLRequest.model_validate(result)
            await app.AGENT_FUNCTION.enforce_folder_access_for_references(
                principal, "workflow.run", imported.model_dump(exclude={"folder_id"})
            )

            # Create v2 with real content
            await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=current_org,
                request=imported,
                workflow_permanent_id=empty_workflow.workflow_permanent_id,
                created_by=user_id,
                edited_by=user_id,
                build_source=build_source,
                created_via="pdf",
            )

            # Update v1 status to published (v1 won't show in list since v2 is latest version)
            await app.DATABASE.workflows.update_workflow(
                workflow_id=empty_workflow.workflow_id,
                organization_id=current_org.organization_id,
                status=WorkflowStatus.published,
            )

            LOG.info(
                "Workflow import completed",
                workflow_permanent_id=empty_workflow.workflow_permanent_id,
                organization_id=current_org.organization_id,
            )
        except Exception as e:
            # Log full error server-side for debugging
            LOG.exception(
                "Workflow import failed",
                workflow_permanent_id=empty_workflow.workflow_permanent_id,
                error=str(e),
                organization_id=current_org.organization_id,
            )

            # Provide sanitized user-facing error message (don't expose internal details/PII)
            sanitized_error = "Import failed. Please verify the PDF content and try again."

            # Mark v1 as import_failed with sanitized error
            await app.DATABASE.workflows.update_workflow(
                workflow_id=empty_workflow.workflow_id,
                organization_id=current_org.organization_id,
                status=WorkflowStatus.import_failed,
                import_error=sanitized_error,
            )

    background_tasks.add_task(process_pdf_import)

    return {
        "workflow_permanent_id": empty_workflow.workflow_permanent_id,
        "status": "importing",
        "file_name": file.filename,
        "organization_id": current_org.organization_id,
        "created_at": empty_workflow.created_at.isoformat(),
    }


@legacy_base_router.put(
    "/workflows/{workflow_id}",
    openapi_extra={
        "requestBody": {
            "content": {"application/x-yaml": {"schema": WorkflowCreateYAMLRequest.model_json_schema()}},
            "required": True,
        },
        "x-fern-sdk-method-name": "update_workflow",
    },
    response_model=Workflow,
    tags=["agent"],
)
@legacy_base_router.put(
    "/workflows/{workflow_id}/",
    openapi_extra={
        "requestBody": {
            "content": {"application/x-yaml": {"schema": WorkflowCreateYAMLRequest.model_json_schema()}},
            "required": True,
        },
    },
    response_model=Workflow,
    include_in_schema=False,
)
async def update_workflow_legacy(
    request: Request,
    workflow_id: str = Path(
        ..., description="The ID of the workflow to update. Workflow ID starts with `wpid_`.", examples=["wpid_123"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    expected_version: Annotated[int | None, Query(ge=1)] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Workflow:
    analytics.capture("skyvern-oss-agent-workflow-update")

    def log_save_rejected(error: Exception) -> None:
        LOG.info(
            "Workflow save rejected",
            organization_id=current_org.organization_id,
            workflow_permanent_id=workflow_id,
            error_type=type(error).__name__,
        )

    # validate the workflow
    raw_yaml = await request.body()
    try:
        workflow_yaml = safe_load_workflow_definition_no_dates(raw_yaml)
    except yaml.YAMLError as exc:
        log_save_rejected(exc)
        raise HTTPException(status_code=422, detail=format_yaml_error(exc))

    try:
        workflow_yaml = _ensure_workflow_yaml_mapping(workflow_yaml)
        ensure_workflow_validation_limits(workflow_yaml)
        workflow_create_request = WorkflowCreateYAMLRequest.model_validate(workflow_yaml)
        _ensure_workflow_request_limits(workflow_create_request)
    except (WorkflowDefinitionLimitError, WorkflowValidationTooComplex) as exc:
        log_save_rejected(exc)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValidationError as e:
        log_save_rejected(e)
        raise
    await _authorize_definition_references(workflow_create_request)
    try:
        workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
            organization=current_org,
            request=workflow_create_request,
            workflow_permanent_id=workflow_id,
            created_by=user_id,
            edited_by=user_id,
            build_source=workflow_build_source_from_user_agent(x_user_agent),
            expected_version=expected_version,
            return_write_result=True,
        )
    except WorkflowDefinitionValidationException as e:
        log_save_rejected(e)
        raise
    except ValidationError as e:
        log_save_rejected(e)
        raise
    except SkyvernHTTPException as e:
        # Bubble up well-formed client errors so they are not converted to 500s
        if 400 <= e.status_code < 500:
            log_save_rejected(e)
        raise
    except WorkflowCreationLockTimeout as exc:
        log_save_rejected(exc)
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Workflow is being updated; retry the save request.",
        ) from exc
    except Exception as e:
        LOG.exception(
            "Failed to update workflow",
            workflow_permanent_id=workflow_id,
            organization_id=current_org.organization_id,
        )
        raise FailedToUpdateWorkflow(workflow_id, "An unexpected error occurred") from e
    if changed_fields:
        await app.AGENT_FUNCTION.on_workflow_updated_by_user(current_org.organization_id, user_id, workflow)
        await app.AGENT_FUNCTION.record_audit_event(
            get_request_principal(),
            AuditEvent(
                organization_id=current_org.organization_id,
                action="workflow.update",
                resource_type="workflow",
                resource_id=workflow.workflow_permanent_id,
                changed_fields=changed_fields,
            ),
        )
    await _redact_inaccessible_workflow_credential_ids([workflow])
    return await _with_code_block_warnings(mask_workflow_for_api(workflow), current_org.organization_id)


@base_router.post(
    "/agents/{workflow_id}",
    response_model=Workflow,
    tags=["Agents"],
    openapi_extra={
        "x-fern-sdk-method-name": "update_workflow",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "curl", "code": UPDATE_WORKFLOW_CODE_SAMPLE_CURL},
                    {"sdk": "python", "code": UPDATE_WORKFLOW_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": UPDATE_WORKFLOW_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Update an agent",
    summary="Update an agent",
    responses={
        200: {"description": "Successfully updated agent"},
        422: {"description": "Invalid agent definition"},
    },
)
@base_router.post(
    "/agents/{workflow_id}/",
    openapi_extra={
        "requestBody": {
            "content": {"application/x-yaml": {"schema": WorkflowCreateYAMLRequest.model_json_schema()}},
            "required": True,
        },
    },
    response_model=Workflow,
    include_in_schema=False,
)
# Backwards-compatible aliases: an agent is a workflow. Hidden from schema in favor of /agents/{...}.
@base_router.post("/workflows/{workflow_id}", response_model=Workflow, include_in_schema=False)
@base_router.post("/workflows/{workflow_id}/", response_model=Workflow, include_in_schema=False)
async def update_workflow(
    data: WorkflowRequest,
    workflow_id: str = Path(
        ..., description="The ID of the agent to update. Starts with `wpid_`.", examples=["wpid_123"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Workflow:
    analytics.capture("skyvern-oss-agent-workflow-update")
    try:
        if data.yaml_definition:
            workflow_json_from_yaml = safe_load_workflow_definition_no_dates(data.yaml_definition)
            # Auto-sanitize block labels and update references for imports
            workflow_json_from_yaml = _sanitize_workflow_yaml_mapping(workflow_json_from_yaml)
            workflow_definition = WorkflowCreateYAMLRequest.model_validate(workflow_json_from_yaml)
        elif data.json_definition:
            workflow_definition = data.json_definition
        else:
            raise HTTPException(
                status_code=422,
                detail="Invalid workflow definition. Workflow should be provided in either yaml or json format.",
            )
        _ensure_workflow_request_limits(workflow_definition)
        await _authorize_definition_references(workflow_definition)
        workflow, changed_fields = await app.WORKFLOW_SERVICE.create_workflow_from_request(
            organization=current_org,
            request=workflow_definition,
            workflow_permanent_id=workflow_id,
            created_by=user_id,
            edited_by=user_id,
            build_source=workflow_build_source_from_user_agent(x_user_agent),
            return_write_result=True,
        )
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=422, detail=format_yaml_error(exc))
    except (WorkflowDefinitionLimitError, WorkflowValidationTooComplex) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkflowDefinitionValidationException as e:
        raise e
    except (HTTPException, SkyvernHTTPException, ValidationError) as e:
        # Bubble up well-formed client errors so they are not converted to 500s
        raise e
    except WorkflowCreationLockTimeout as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Workflow is being updated; retry the save request.",
        ) from exc
    except Exception as e:
        LOG.exception(
            "Failed to update workflow",
            exc_info=True,
            organization_id=current_org.organization_id,
            workflow_permanent_id=workflow_id,
        )
        raise FailedToUpdateWorkflow(workflow_id, "An unexpected error occurred") from e
    if changed_fields:
        await app.AGENT_FUNCTION.on_workflow_updated_by_user(current_org.organization_id, user_id, workflow)
        await app.AGENT_FUNCTION.record_audit_event(
            get_request_principal(),
            AuditEvent(
                organization_id=current_org.organization_id,
                action="workflow.update",
                resource_type="workflow",
                resource_id=workflow.workflow_permanent_id,
                changed_fields=changed_fields,
            ),
        )
    await _redact_inaccessible_workflow_credential_ids([workflow])
    return await _with_code_block_warnings(mask_workflow_for_api(workflow), current_org.organization_id)


@legacy_base_router.delete(
    "/workflows/{workflow_id}",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "delete_workflow",
    },
)
@legacy_base_router.delete("/workflows/{workflow_id}/", include_in_schema=False)
@base_router.post(
    "/agents/{workflow_id}/delete",
    tags=["Agents"],
    openapi_extra={
        "x-fern-sdk-method-name": "delete_workflow",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": DELETE_WORKFLOW_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": DELETE_WORKFLOW_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Delete an agent",
    summary="Delete an agent",
    responses={
        200: {"description": "Successfully deleted agent"},
        404: {"description": "Agent not found"},
    },
)
@base_router.post("/agents/{workflow_id}/delete/", include_in_schema=False)
# Backwards-compatible aliases: an agent is a workflow. Hidden from schema in favor of /agents/{...}/delete.
@base_router.post("/workflows/{workflow_id}/delete", include_in_schema=False)
@base_router.post("/workflows/{workflow_id}/delete/", include_in_schema=False)
async def delete_workflow(
    workflow_id: str = Path(
        ..., description="The ID of the agent to delete. Starts with `wpid_`.", examples=["wpid_123"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    analytics.capture("skyvern-oss-agent-workflow-delete")
    expected_folder_assignment = await app.AGENT_FUNCTION.enforce_workflow_delete(
        get_request_principal(), workflow_id, current_org.organization_id
    )
    try:
        soft_delete_workflow = app.WORKFLOW_SERVICE.soft_delete_workflow_by_permanent_id
        if expected_folder_assignment is None:
            deleted_schedules, deleted_workflow_id = await soft_delete_workflow(
                workflow_id, current_org.organization_id
            )
        else:
            deleted_schedules, deleted_workflow_id = await soft_delete_workflow(
                workflow_id,
                current_org.organization_id,
                expected_folder_assignment=expected_folder_assignment,
            )
    except WorkflowFolderChangedError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except WorkflowCreationLockTimeout as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Workflow is being updated; retry the delete request.",
        ) from exc
    # Audit before the cancellable backend cleanup: the delete has already committed. Schedules are soft-deleted
    # even when no live workflow was, so their backend schedules are deleted either way.
    try:
        if deleted_workflow_id is not None:
            await app.AGENT_FUNCTION.record_audit_event(
                get_request_principal(),
                AuditEvent(
                    organization_id=current_org.organization_id,
                    action="workflow.delete",
                    resource_type="workflow",
                    resource_id=deleted_workflow_id,
                ),
            )
    finally:
        await app.WORKFLOW_SERVICE.delete_backend_schedules(
            deleted_schedules, organization_id=current_org.organization_id
        )
    if deleted_workflow_id is None:
        raise WorkflowNotFound(workflow_permanent_id=workflow_id)


################# Folder Endpoints #################
@legacy_base_router.post("/folders", response_model=Folder, tags=["agent"], include_in_schema=False)
@legacy_base_router.post("/folders/", response_model=Folder, include_in_schema=False)
@base_router.post(
    "/folders",
    response_model=Folder,
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "create_folder",
    },
    description="Create a new folder to organize workflows",
    summary="Create folder",
    responses={
        200: {"description": "Successfully created folder"},
        400: {"description": "Invalid request"},
    },
)
@base_router.post("/folders/", response_model=Folder, include_in_schema=False)
async def create_folder(
    data: FolderCreate,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Folder:
    analytics.capture("skyvern-oss-folder-create")
    folder_model = await app.DATABASE.folders.create_folder(
        organization_id=current_org.organization_id,
        title=data.title,
        description=data.description,
    )
    await record_request_audit_event(
        current_org.organization_id, "workflow_folder.create", "workflow_folder", folder_model.folder_id
    )
    workflow_count = await app.DATABASE.folders.get_folder_workflow_count(
        folder_id=folder_model.folder_id,
        organization_id=current_org.organization_id,
    )
    return Folder(
        folder_id=folder_model.folder_id,
        organization_id=folder_model.organization_id,
        title=folder_model.title,
        description=folder_model.description,
        workflow_count=workflow_count,
        created_at=folder_model.created_at,
        modified_at=folder_model.modified_at,
    )


@legacy_base_router.get("/folders/{folder_id}", response_model=Folder, tags=["agent"], include_in_schema=False)
@legacy_base_router.get("/folders/{folder_id}/", response_model=Folder, include_in_schema=False)
@base_router.get(
    "/folders/{folder_id}",
    response_model=Folder,
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_folder",
    },
    description="Get a specific folder by ID",
    summary="Get folder",
    responses={
        200: {"description": "Successfully retrieved folder"},
        404: {"description": "Folder not found"},
    },
)
@base_router.get("/folders/{folder_id}/", response_model=Folder, include_in_schema=False)
async def get_folder(
    folder_id: str = Path(..., description="Folder ID", examples=["fld_123"]),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Folder:
    folder = await app.DATABASE.folders.get_folder(
        folder_id=folder_id,
        organization_id=current_org.organization_id,
    )
    if not folder:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Folder {folder_id} not found")

    workflow_count = await app.DATABASE.folders.get_folder_workflow_count(
        folder_id=folder.folder_id,
        organization_id=current_org.organization_id,
    )
    return Folder(
        folder_id=folder.folder_id,
        organization_id=folder.organization_id,
        title=folder.title,
        description=folder.description,
        workflow_count=workflow_count,
        created_at=folder.created_at,
        modified_at=folder.modified_at,
    )


@legacy_base_router.get("/folders", response_model=list[Folder], tags=["agent"], include_in_schema=False)
@legacy_base_router.get("/folders/", response_model=list[Folder], include_in_schema=False)
@base_router.get(
    "/folders",
    response_model=list[Folder],
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_folders",
    },
    description="Get all folders for the organization",
    summary="Get folders",
    responses={
        200: {"description": "Successfully retrieved folders"},
    },
)
@base_router.get("/folders/", response_model=list[Folder], include_in_schema=False)
async def get_folders(
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number"),
    page_size: int = Query(100, ge=1, le=500, description="Number of folders per page"),
    search: str | None = Query(None, description="Search folders by title or description"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[Folder]:
    folders = await app.DATABASE.folders.get_folders(
        organization_id=current_org.organization_id,
        page=page,
        page_size=page_size,
        search_query=search,
    )

    # Get workflow counts for all folders in a single query
    if folders:
        folder_ids = [folder.folder_id for folder in folders]
        workflow_counts = await app.DATABASE.folders.get_folder_workflow_counts_batch(
            folder_ids=folder_ids,
            organization_id=current_org.organization_id,
        )
    else:
        workflow_counts = {}

    # Build result with workflow counts
    result = []
    for folder in folders:
        result.append(
            Folder(
                folder_id=folder.folder_id,
                organization_id=folder.organization_id,
                title=folder.title,
                description=folder.description,
                workflow_count=workflow_counts.get(folder.folder_id, 0),
                created_at=folder.created_at,
                modified_at=folder.modified_at,
            )
        )

    return result


@base_router.get(
    "/browser_types",
    tags=["Server"],
    response_model=list[BrowserTypeOption],
    description=(
        "List the selectable browser engines for the workflow/run browser_type setting. The list is "
        "runtime-capability aware: a runtime that can honor an explicit engine (the cloud "
        "dynamic-browser capability) returns all supported engines, while a runtime without it "
        "(OSS/self-host) returns an empty list rather than advertising selections the server would "
        "reject."
    ),
    summary="List selectable browser types",
    openapi_extra={
        "x-fern-sdk-method-name": "get_browser_types",
    },
    responses={200: {"description": "Successfully listed selectable browser types"}},
)
# Backwards-compatible aliases (legacy prefix + trailing slash); hidden from schema in favor of the
# canonical /browser_types above.
@legacy_base_router.get("/browser_types", response_model=list[BrowserTypeOption], include_in_schema=False)
@legacy_base_router.get("/browser_types/", response_model=list[BrowserTypeOption], include_in_schema=False)
@base_router.get("/browser_types/", response_model=list[BrowserTypeOption], include_in_schema=False)
async def get_browser_types(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[BrowserTypeOption]:
    """Selectable browser engines for the workflow/run browser_type setting, generated from the
    BrowserType domain enum. Capability-gated: only advertised where the runtime can actually honor an
    explicit selection (the cloud dynamic-browser creator is registered); OSS/self-host returns []."""
    if not runtime_supports_browser_type_selection():
        return []
    return supported_browser_type_options()


@legacy_base_router.get("/agent_step_tools", response_model=list[AgentStepToolOption], include_in_schema=False)
async def get_agent_step_tools(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[AgentStepToolOption]:
    return tool_options_with_data_flow()


@legacy_base_router.put("/folders/{folder_id}", response_model=Folder, tags=["agent"], include_in_schema=False)
@legacy_base_router.put("/folders/{folder_id}/", response_model=Folder, include_in_schema=False)
@base_router.put(
    "/folders/{folder_id}",
    response_model=Folder,
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "update_folder",
    },
    description="Update a folder's title or description",
    summary="Update folder",
    responses={
        200: {"description": "Successfully updated folder"},
        404: {"description": "Folder not found"},
    },
)
@base_router.put("/folders/{folder_id}/", response_model=Folder, include_in_schema=False)
async def update_folder(
    folder_id: str = Path(..., description="Folder ID", examples=["fld_123"]),
    data: FolderUpdate = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Folder:
    folder = await app.DATABASE.folders.update_folder(
        folder_id=folder_id,
        organization_id=current_org.organization_id,
        title=data.title,
        description=data.description,
    )
    if not folder:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Folder {folder_id} not found")

    changed_fields = tuple(
        name for name, value in (("title", data.title), ("description", data.description)) if value is not None
    )
    if changed_fields:
        await record_request_audit_event(
            current_org.organization_id,
            "workflow_folder.update",
            "workflow_folder",
            folder.folder_id,
            changed_fields=changed_fields,
        )
    workflow_count = await app.DATABASE.folders.get_folder_workflow_count(
        folder_id=folder.folder_id,
        organization_id=current_org.organization_id,
    )
    return Folder(
        folder_id=folder.folder_id,
        organization_id=folder.organization_id,
        title=folder.title,
        description=folder.description,
        workflow_count=workflow_count,
        created_at=folder.created_at,
        modified_at=folder.modified_at,
    )


@legacy_base_router.delete("/folders/{folder_id}", tags=["agent"], include_in_schema=False)
@legacy_base_router.delete("/folders/{folder_id}/", include_in_schema=False)
@base_router.delete(
    "/folders/{folder_id}",
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "delete_folder",
    },
    description="Delete a folder. Optionally delete all workflows in the folder.",
    summary="Delete folder",
    responses={
        200: {"description": "Successfully deleted folder"},
        404: {"description": "Folder not found"},
    },
)
@base_router.delete("/folders/{folder_id}/", include_in_schema=False)
async def delete_folder(
    folder_id: str = Path(..., description="Folder ID", examples=["fld_123"]),
    delete_workflows: bool = Query(False, description="If true, also delete all workflows in this folder"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> dict:
    analytics.capture("skyvern-oss-folder-delete")
    expected_workflow_permanent_ids: set[str] | None = None
    if delete_workflows:
        workflow_ids = await app.DATABASE.folders.get_workflow_permanent_ids_in_folder(
            folder_id, current_org.organization_id
        )
        expected_workflow_permanent_ids = set(workflow_ids)
        await app.AGENT_FUNCTION.enforce_workflow_deletes(
            get_request_principal(), expected_workflow_permanent_ids, current_org.organization_id
        )
    try:
        deleted_folder = await app.DATABASE.folders.soft_delete_folder(
            folder_id=folder_id,
            organization_id=current_org.organization_id,
            delete_workflows=delete_workflows,
            expected_workflow_permanent_ids=expected_workflow_permanent_ids,
        )
    except FolderWorkflowSetChangedError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if deleted_folder is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Folder {folder_id} not found")
    # Audit before the cancellable backend cleanup: the delete has already committed.
    try:
        await record_request_audit_event(
            current_org.organization_id,
            "workflow_folder.delete",
            "workflow_folder",
            folder_id,
            changed_fields=("delete_workflows",) if delete_workflows else (),
            related_resource_ids=tuple(deleted_folder.workflow_permanent_ids),
        )
    finally:
        await app.WORKFLOW_SERVICE.delete_backend_schedules(
            deleted_folder.deleted_schedules, organization_id=current_org.organization_id
        )
    return {"status": "deleted", "folder_id": folder_id, "workflows_deleted": delete_workflows}


@legacy_base_router.put(
    "/workflows/{workflow_permanent_id}/folder", response_model=Workflow, tags=["agent"], include_in_schema=False
)
@legacy_base_router.put("/workflows/{workflow_permanent_id}/folder/", response_model=Workflow, include_in_schema=False)
@base_router.put(
    "/workflows/{workflow_permanent_id}/folder",
    response_model=Workflow,
    tags=["Folders"],
    openapi_extra={
        "x-fern-sdk-method-name": "update_workflow_folder",
    },
    description="Update a workflow's folder assignment for the latest version",
    summary="Update agent folder",
    responses={
        200: {"description": "Successfully updated workflow folder"},
        404: {"description": "Workflow not found"},
        400: {"description": "Folder not found"},
    },
)
@base_router.put("/workflows/{workflow_permanent_id}/folder/", response_model=Workflow, include_in_schema=False)
async def update_workflow_folder(
    workflow_permanent_id: str = Path(..., description="Workflow permanent ID", examples=["wpid_123"]),
    data: UpdateWorkflowFolderRequest = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Workflow:
    try:
        await _enforce_folder_access("workflow.move", {"workflow_permanent_id": workflow_permanent_id})
        if data.folder_id:
            await _enforce_folder_access("workflow.create", {"folder_id": data.folder_id})
        workflow = await app.DATABASE.folders.update_workflow_folder(
            workflow_permanent_id=workflow_permanent_id,
            organization_id=current_org.organization_id,
            folder_id=data.folder_id,
        )
        if not workflow:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Workflow {workflow_permanent_id} not found"
            )

        await record_request_audit_event(
            current_org.organization_id,
            "workflow.update",
            "workflow",
            workflow.workflow_permanent_id,
            changed_fields=("folder_id",),
            related_resource_ids=(workflow.folder_id,) if workflow.folder_id else (),
        )
        await _redact_inaccessible_workflow_credential_ids([workflow])
        return mask_workflow_for_api(workflow)
    except ValueError as e:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


async def _assert_workflow_in_org(workflow_permanent_id: str, organization_id: str) -> None:
    """404 when the wpid does not belong to the caller's org. Centralizes the
    existence/isolation check across the tag routes."""
    workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )
    if workflow is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow {workflow_permanent_id} not found",
        )


async def _assert_workflow_run_in_org(workflow_run_id: str, organization_id: str) -> None:
    workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    if workflow_run is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow run {workflow_run_id} not found",
        )


def _tag_event_to_response(row: Any) -> TagResponse:
    return TagResponse(key=row.key, value=row.value, source=row.source, set_at=row.set_at, set_by=row.set_by)


def _validate_path_key(key: str) -> None:
    """Apply the same reserved-namespace + shape rules to a URL-path tag key
    that ``normalize_tags`` applies to SET-body keys. Path violations surface
    as 400 (vs 422 for body — the offending value comes from the URL, not the
    request body)."""
    try:
        _assert_user_key_writable(key)
    except ValueError as e:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


async def _apply_tag_changes_with_retry(
    *,
    workflow_permanent_id: str,
    organization_id: str,
    sets: dict[str, str],
    deletes: set[str],
    context: TagWriteContext,
    label_sets: list[str] | None = None,
    label_deletes: list[str] | None = None,
    colors: dict[str, str] | None = None,
) -> bool:
    """Wrap ``apply_tag_changes`` with one IntegrityError retry: concurrent
    same-identity SETs race the partial UNIQUE; last-write-wins, else 409.
    Returns whether any tag changed."""
    for attempt in range(2):
        try:
            return bool(
                await app.DATABASE.tags.apply_tag_changes(
                    workflow_permanent_id=workflow_permanent_id,
                    organization_id=organization_id,
                    sets=sets,
                    deletes=deletes,
                    context=context,
                    label_sets=label_sets,
                    label_deletes=label_deletes,
                    colors=colors,
                )
            )
        except IntegrityError:
            if attempt == 0:
                await asyncio.sleep(random.uniform(0.01, 0.05))
                continue
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Tag write conflicted with a concurrent update; please retry",
            )
    return False


async def _apply_run_tag_changes_with_retry(
    *,
    workflow_run_id: str,
    organization_id: str,
    sets: dict[str, str],
    deletes: set[str],
    context: TagWriteContext,
    label_sets: list[str] | None = None,
    label_deletes: list[str] | None = None,
    colors: dict[str, str] | None = None,
) -> bool:
    """Wrap ``apply_run_tag_changes`` with the same concurrency behavior as
    workflow tags. Org-mismatch is mapped to the route-level 404 contract."""
    for attempt in range(2):
        try:
            return bool(
                await app.DATABASE.tags.apply_run_tag_changes(
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                    sets=sets,
                    deletes=deletes,
                    context=context,
                    label_sets=label_sets,
                    label_deletes=label_deletes,
                    colors=colors,
                )
            )
        except RunTagWorkflowRunMismatch as e:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"Workflow run {workflow_run_id} not found",
            ) from e
        except IntegrityError:
            if attempt == 0:
                await asyncio.sleep(random.uniform(0.01, 0.05))
                continue
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Tag write conflicted with a concurrent update; please retry",
            )
    return False


async def _rename_tag_value_with_retry(
    *,
    organization_id: str,
    key: str,
    old_value: str,
    new_value: str,
    context: TagWriteContext,
) -> TagValueRenameResult | None:
    """Wrap ``rename_tag_value`` with one IntegrityError retry: a concurrent SET on
    ``(key, new_value)`` can race the active-SET partial UNIQUE between the rename's
    collision check and its new SET inserts; last-write-wins on retry, else 409
    (mirrors ``_apply_tag_changes_with_retry``). ``TagValueRenameCollision`` is a
    deterministic conflict and is mapped to 409 by the caller, not retried here."""
    for attempt in range(2):
        try:
            return await app.DATABASE.tags.rename_tag_value(
                organization_id=organization_id,
                key=key,
                old_value=old_value,
                new_value=new_value,
                context=context,
            )
        except IntegrityError:
            if attempt == 0:
                await asyncio.sleep(random.uniform(0.01, 0.05))
                continue
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail="Tag value rename conflicted with a concurrent update; please retry",
            )
    return None


async def require_workflow_tagging(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    if not await app.AGENT_FUNCTION.is_workflow_tagging_enabled(current_org.organization_id):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Workflow tagging is not enabled for this organization.",
        )


@legacy_base_router.post(
    "/workflows/{workflow_permanent_id}/tags",
    response_model=TagsResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.post(
    "/workflows/{workflow_permanent_id}/tags/", response_model=TagsResponse, include_in_schema=False
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/tags",
    response_model=TagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "apply_workflow_tags"},
    description="Atomically apply tag changes to a workflow. Sets and deletes happen in one transaction; "
    "same-key collisions resolve set-wins.",
    summary="Apply agent tags",
    responses={
        200: {"description": "Successfully applied tag changes"},
        404: {"description": "Workflow not found"},
        422: {"description": "Invalid tag key or value"},
    },
)
@base_router.post("/workflows/{workflow_permanent_id}/tags/", response_model=TagsResponse, include_in_schema=False)
async def apply_workflow_tags(
    workflow_permanent_id: str = Path(..., description="Workflow permanent ID", examples=["wpid_123"]),
    data: TagApplyRequest = Body(...),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagsResponse:
    analytics.capture("skyvern-oss-workflow-tags-apply")
    organization_id = caller.organization.organization_id
    await _assert_workflow_in_org(workflow_permanent_id, organization_id)

    write_ctx = _tag_write_context_from_caller(caller)
    # A tag's key is its group; grouped tags are keyed (last-wins per group),
    # standalone labels (no key) are addressed by value.
    grouped_sets: dict[str, str] = {tag.key: tag.value for tag in data.tags if tag.key is not None}
    label_sets: list[str] = [tag.value for tag in data.tags if tag.key is None]
    grouped_deletes: set[str] = {d.key for d in data.tags_to_delete if d.key is not None}
    label_deletes: list[str] = [d.value for d in data.tags_to_delete if d.key is None and d.value is not None]
    try:
        tags_changed = await _apply_tag_changes_with_retry(
            workflow_permanent_id=workflow_permanent_id,
            organization_id=organization_id,
            sets=grouped_sets,
            deletes=grouped_deletes,
            context=write_ctx,
            label_sets=label_sets,
            label_deletes=label_deletes,
            colors=data.colors,
        )
    except ValueError as e:
        # Cap-breach is the only ValueError surfaced; treat as 422 (user input).
        raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    if tags_changed:
        await record_request_audit_event(
            organization_id, "workflow.update", "workflow", workflow_permanent_id, changed_fields=("tags",)
        )
    return await _build_tags_response(workflow_permanent_id, organization_id)


@legacy_base_router.delete(
    "/workflows/{workflow_permanent_id}/tags/{key}",
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.delete("/workflows/{workflow_permanent_id}/tags/{key}/", include_in_schema=False)
@base_router.delete(
    "/workflows/{workflow_permanent_id}/tags/{key}",
    response_model=TagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "delete_workflow_tag"},
    description="Soft-delete a single tag from a workflow. Writes a DELETE event row.",
    summary="Delete agent tag",
    responses={
        200: {"description": "Successfully deleted tag (or no-op if absent)"},
        404: {"description": "Workflow not found"},
    },
)
@base_router.delete(
    "/workflows/{workflow_permanent_id}/tags/{key}/", response_model=TagsResponse, include_in_schema=False
)
async def delete_workflow_tag(
    workflow_permanent_id: str = Path(..., description="Workflow permanent ID", examples=["wpid_123"]),
    key: str = Path(..., description="Tag key to delete", examples=["env"]),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagsResponse:
    analytics.capture("skyvern-oss-workflow-tags-delete")
    organization_id = caller.organization.organization_id
    _validate_path_key(key)
    await _assert_workflow_in_org(workflow_permanent_id, organization_id)

    write_ctx = _tag_write_context_from_caller(caller)
    tags_changed = await _apply_tag_changes_with_retry(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
        sets={},
        deletes={key},
        context=write_ctx,
    )
    if tags_changed:
        await record_request_audit_event(
            organization_id, "workflow.update", "workflow", workflow_permanent_id, changed_fields=("tags",)
        )
    return await _build_tags_response(workflow_permanent_id, organization_id)


@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/tags",
    response_model=TagsResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/tags/", response_model=TagsResponse, include_in_schema=False
)
@base_router.get(
    "/workflows/{workflow_permanent_id}/tags",
    response_model=TagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "get_workflow_tags"},
    description="Get the current tag state for a workflow.",
    summary="Get agent tags",
    responses={
        200: {"description": "Successfully retrieved tags"},
        404: {"description": "Workflow not found"},
    },
)
@base_router.get("/workflows/{workflow_permanent_id}/tags/", response_model=TagsResponse, include_in_schema=False)
async def get_workflow_tags(
    workflow_permanent_id: str = Path(..., description="Workflow permanent ID", examples=["wpid_123"]),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagsResponse:
    organization_id = current_org.organization_id
    await _assert_workflow_in_org(workflow_permanent_id, organization_id)
    return await _build_tags_response(workflow_permanent_id, organization_id)


async def _build_tags_response(workflow_permanent_id: str, organization_id: str) -> TagsResponse:
    """Read active SET event rows and project them into the response shape.
    Sorted by (key, value) — standalone labels (null key) first — for stable output."""
    rows = await app.DATABASE.tags.get_active_tag_events_for_workflow(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )
    tags = [_tag_event_to_response(row) for row in rows if row.value is not None]
    # Sort standalone labels (null key) first, then grouped by key, then value.
    tags.sort(key=lambda t: (t.key is not None, t.key or "", t.value))
    return TagsResponse(workflow_permanent_id=workflow_permanent_id, tags=tags)


@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/tags/history",
    response_model=TagHistoryResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/tags/history/",
    response_model=TagHistoryResponse,
    include_in_schema=False,
)
@base_router.get(
    "/workflows/{workflow_permanent_id}/tags/history",
    response_model=TagHistoryResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "get_workflow_tag_history"},
    description="Chronological tag-event log for a workflow (newest first). Includes SET and DELETE events.",
    summary="Get agent tag history",
    responses={
        200: {"description": "Successfully retrieved tag history"},
        404: {"description": "Workflow not found"},
    },
)
@base_router.get(
    "/workflows/{workflow_permanent_id}/tags/history/",
    response_model=TagHistoryResponse,
    include_in_schema=False,
)
async def get_workflow_tag_history(
    workflow_permanent_id: str = Path(..., description="Workflow permanent ID", examples=["wpid_123"]),
    limit: int = Query(100, ge=1, le=500, description="Max events to return"),
    since: datetime | None = Query(None, description="Only return events at or after this timestamp"),
    key: str | None = Query(None, description="Filter to events for a single tag key"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagHistoryResponse:
    organization_id = current_org.organization_id
    await _assert_workflow_in_org(workflow_permanent_id, organization_id)
    rows = await app.DATABASE.tags.get_tag_event_history(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
        limit=limit,
        since=since,
        key=key,
    )
    return TagHistoryResponse(
        workflow_permanent_id=workflow_permanent_id,
        events=[TagHistoryItem.model_validate(r) for r in rows],
    )


@legacy_base_router.post(
    "/runs/{workflow_run_id}/tags",
    response_model=RunTagsResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.post("/runs/{workflow_run_id}/tags/", response_model=RunTagsResponse, include_in_schema=False)
@base_router.post(
    "/runs/{workflow_run_id}/tags",
    response_model=RunTagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "apply_run_tags"},
    description="Atomically apply tag changes to a workflow run. Sets and deletes happen in one transaction; "
    "same-key collisions resolve set-wins.",
    summary="Apply run tags",
    responses={
        200: {"description": "Successfully applied tag changes"},
        404: {"description": "Workflow run not found"},
        422: {"description": "Invalid tag key or value"},
    },
)
@base_router.post("/runs/{workflow_run_id}/tags/", response_model=RunTagsResponse, include_in_schema=False)
async def apply_run_tags(
    workflow_run_id: str = Path(..., description="Workflow run ID", examples=["wr_123"]),
    data: TagApplyRequest = Body(...),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagsResponse:
    analytics.capture("skyvern-oss-run-tags-apply")
    organization_id = caller.organization.organization_id

    write_ctx = _tag_write_context_from_caller(caller)
    grouped_sets: dict[str, str] = {tag.key: tag.value for tag in data.tags if tag.key is not None}
    label_sets: list[str] = [tag.value for tag in data.tags if tag.key is None]
    grouped_deletes: set[str] = {d.key for d in data.tags_to_delete if d.key is not None}
    label_deletes: list[str] = [d.value for d in data.tags_to_delete if d.key is None and d.value is not None]
    try:
        tags_changed = await _apply_run_tag_changes_with_retry(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            sets=grouped_sets,
            deletes=grouped_deletes,
            context=write_ctx,
            label_sets=label_sets,
            label_deletes=label_deletes,
            colors=data.colors,
        )
    except ValueError as e:
        raise HTTPException(status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    if tags_changed:
        await record_request_audit_event(
            organization_id, "workflow_run.update", "workflow_run", workflow_run_id, changed_fields=("tags",)
        )
    return await _build_run_tags_response(workflow_run_id, organization_id)


@legacy_base_router.delete(
    "/runs/{workflow_run_id}/tags/{key}",
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.delete("/runs/{workflow_run_id}/tags/{key}/", include_in_schema=False)
@base_router.delete(
    "/runs/{workflow_run_id}/tags/{key}",
    response_model=RunTagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "delete_run_tag"},
    description="Soft-delete a single grouped tag from a workflow run. Writes a DELETE event row.",
    summary="Delete run tag",
    responses={
        200: {"description": "Successfully deleted tag (or no-op if absent)"},
        404: {"description": "Workflow run not found"},
    },
)
@base_router.delete("/runs/{workflow_run_id}/tags/{key}/", response_model=RunTagsResponse, include_in_schema=False)
async def delete_run_tag(
    workflow_run_id: str = Path(..., description="Workflow run ID", examples=["wr_123"]),
    key: str = Path(..., description="Tag key to delete", examples=["env"]),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagsResponse:
    analytics.capture("skyvern-oss-run-tags-delete")
    organization_id = caller.organization.organization_id
    _validate_path_key(key)

    write_ctx = _tag_write_context_from_caller(caller)
    tags_changed = await _apply_run_tag_changes_with_retry(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        sets={},
        deletes={key},
        context=write_ctx,
    )
    if tags_changed:
        await record_request_audit_event(
            organization_id, "workflow_run.update", "workflow_run", workflow_run_id, changed_fields=("tags",)
        )
    return await _build_run_tags_response(workflow_run_id, organization_id)


@legacy_base_router.get(
    "/runs/{workflow_run_id}/tags",
    response_model=RunTagsResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.get("/runs/{workflow_run_id}/tags/", response_model=RunTagsResponse, include_in_schema=False)
@base_router.get(
    "/runs/{workflow_run_id}/tags",
    response_model=RunTagsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "get_run_tags"},
    description="Get the current tag state for a workflow run.",
    summary="Get run tags",
    responses={
        200: {"description": "Successfully retrieved tags"},
        404: {"description": "Workflow run not found"},
    },
)
@base_router.get("/runs/{workflow_run_id}/tags/", response_model=RunTagsResponse, include_in_schema=False)
async def get_run_tags(
    workflow_run_id: str = Path(..., description="Workflow run ID", examples=["wr_123"]),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagsResponse:
    organization_id = current_org.organization_id
    await _assert_workflow_run_in_org(workflow_run_id, organization_id)
    return await _build_run_tags_response(workflow_run_id, organization_id)


async def _build_run_tags_response(workflow_run_id: str, organization_id: str) -> RunTagsResponse:
    rows = await app.DATABASE.tags.get_active_tag_events_for_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    tags = [_tag_event_to_response(row) for row in rows if row.value is not None]
    tags.sort(key=lambda t: (t.key is not None, t.key or "", t.value))
    return RunTagsResponse(workflow_run_id=workflow_run_id, tags=tags)


@legacy_base_router.get(
    "/runs/{workflow_run_id}/tags/history",
    response_model=RunTagHistoryResponse,
    tags=["agent"],
    include_in_schema=False,
)
@legacy_base_router.get(
    "/runs/{workflow_run_id}/tags/history/",
    response_model=RunTagHistoryResponse,
    include_in_schema=False,
)
@base_router.get(
    "/runs/{workflow_run_id}/tags/history",
    response_model=RunTagHistoryResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "get_run_tag_history"},
    description="Chronological tag-event log for a workflow run (newest first). Includes SET and DELETE events.",
    summary="Get run tag history",
    responses={
        200: {"description": "Successfully retrieved tag history"},
        404: {"description": "Workflow run not found"},
    },
)
@base_router.get(
    "/runs/{workflow_run_id}/tags/history/",
    response_model=RunTagHistoryResponse,
    include_in_schema=False,
)
async def get_run_tag_history(
    workflow_run_id: str = Path(..., description="Workflow run ID", examples=["wr_123"]),
    limit: int = Query(100, ge=1, le=500, description="Max events to return"),
    since: datetime | None = Query(None, description="Only return events at or after this timestamp"),
    key: str | None = Query(None, description="Filter to events for a single tag key"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagHistoryResponse:
    organization_id = current_org.organization_id
    await _assert_workflow_run_in_org(workflow_run_id, organization_id)
    rows = await app.DATABASE.tags.get_run_tag_event_history(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        limit=limit,
        since=since,
        key=key,
    )
    return RunTagHistoryResponse(
        workflow_run_id=workflow_run_id,
        events=[TagHistoryItem.model_validate(r) for r in rows],
    )


@legacy_base_router.get("/tag-keys", response_model=list[TagKey], tags=["agent"], include_in_schema=False)
@legacy_base_router.get("/tag-keys/", response_model=list[TagKey], include_in_schema=False)
@base_router.get(
    "/tag-keys",
    response_model=list[TagKey],
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "list_tag_keys"},
    description="List all tag keys registered for the organization with their descriptions.",
    summary="List tag keys",
    responses={200: {"description": "Successfully retrieved tag keys"}},
)
@base_router.get("/tag-keys/", response_model=list[TagKey], include_in_schema=False)
async def list_tag_keys(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> list[TagKey]:
    organization_id = current_org.organization_id
    # Registry rows carry no folder, so they are listed only for callers who can see every folder.
    if await app.AGENT_FUNCTION.accessible_workflow_folder_ids(get_request_principal()) is not None:
        return []
    rows = await app.DATABASE.tags.list_tag_keys(organization_id=organization_id)
    counts = await app.DATABASE.tags.count_active_workflows_per_key(organization_id=organization_id)
    return [TagKey(key=row.key, description=row.description, workflow_count=counts.get(row.key, 0)) for row in rows]


@legacy_base_router.patch("/tag-keys/{key}", response_model=TagKey, tags=["agent"], include_in_schema=False)
@legacy_base_router.patch("/tag-keys/{key}/", response_model=TagKey, include_in_schema=False)
@base_router.patch(
    "/tag-keys/{key}",
    response_model=TagKey,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "update_tag_key"},
    description="Update the description for a tag key.",
    summary="Update tag key",
    responses={
        200: {"description": "Successfully updated tag key"},
        404: {"description": "Tag key not found"},
        422: {"description": "Description too long"},
    },
)
@base_router.patch("/tag-keys/{key}/", response_model=TagKey, include_in_schema=False)
async def update_tag_key(
    key: str = Path(..., description="Tag key to update"),
    data: TagKeyUpdate = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagKey:
    _validate_path_key(key)
    organization_id = current_org.organization_id
    row = await app.DATABASE.tags.update_tag_key_description(
        organization_id=organization_id,
        key=key,
        description=data.description,
    )
    if row is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Tag key '{key}' not found")
    await record_request_audit_event(organization_id, "tag.update", "tag", row.key, changed_fields=("description",))
    # Populate the real count so PATCH and GET /tag-keys agree (the ORM row
    # has no count attribute, so model_validate would default it to 0).
    counts = await app.DATABASE.tags.count_active_workflows_per_key(organization_id=organization_id)
    return TagKey(key=row.key, description=row.description, workflow_count=counts.get(row.key, 0))


@legacy_base_router.delete("/tag-keys/{key}", tags=["agent"], include_in_schema=False)
@legacy_base_router.delete("/tag-keys/{key}/", include_in_schema=False)
@base_router.delete(
    "/tag-keys/{key}",
    response_model=TagKeyDeleteResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "delete_tag_key"},
    description="Delete a tag key from the organization registry and remove that tag from every workflow that "
    "currently has it (cascade). Returns how many workflows the tag was removed from.",
    summary="Delete tag key",
    responses={
        200: {"description": "Successfully deleted tag key"},
        404: {"description": "Tag key not found"},
    },
)
@base_router.delete("/tag-keys/{key}/", response_model=TagKeyDeleteResponse, include_in_schema=False)
async def delete_tag_key(
    key: str = Path(..., description="Tag key to delete", examples=["env"]),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagKeyDeleteResponse:
    analytics.capture("skyvern-oss-tag-key-delete")
    _validate_path_key(key)
    await _require_write_in_every_folder()
    context = _tag_write_context_from_caller(caller)
    organization_id = caller.organization.organization_id
    delete_result = await app.DATABASE.tags.delete_tag_key(
        organization_id=organization_id,
        key=key,
        context=context,
    )
    if delete_result is None:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=f"Tag key '{key}' not found")
    await record_request_audit_event(organization_id, "tag.delete", "tag", key)
    return TagKeyDeleteResponse(
        key=key,
        removed_from_workflow_count=delete_result.removed_from_workflow_count,
        removed_from_run_count=delete_result.removed_from_run_count,
        removed_count=delete_result.removed_count,
    )


@legacy_base_router.get("/tag-values", response_model=list[TagValue], tags=["agent"], include_in_schema=False)
@legacy_base_router.get("/tag-values/", response_model=list[TagValue], include_in_schema=False)
@base_router.get(
    "/tag-values",
    response_model=list[TagValue],
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "list_tag_values"},
    description="List the palette color and current workflow usage count for each grouped tag (key, value) "
    "for the organization. The frontend joins these onto tags by (key, value); workflow_count is the number "
    "of non-deleted workflows carrying the label and powers the per-label usage and delete blast-radius warnings.",
    summary="List tag values",
    responses={200: {"description": "Successfully retrieved tag values"}},
)
@base_router.get("/tag-values/", response_model=list[TagValue], include_in_schema=False)
async def list_tag_values(
    key: str | None = Query(None, description="Filter to values for a single tag key"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> list[TagValue]:
    organization_id = current_org.organization_id
    if await app.AGENT_FUNCTION.accessible_workflow_folder_ids(get_request_principal()) is not None:
        return []
    rows = await app.DATABASE.tags.list_tag_values(organization_id=organization_id, key=key)
    counts = await app.DATABASE.tags.count_active_workflows_per_value(organization_id=organization_id)
    return [
        TagValue(
            key=row.key,
            value=row.value,
            color=row.color,
            workflow_count=counts.get((row.key, row.value), 0),
        )
        for row in rows
    ]


@legacy_base_router.post("/tag-values", response_model=TagValue, tags=["agent"], include_in_schema=False)
@legacy_base_router.post("/tag-values/", response_model=TagValue, include_in_schema=False)
@base_router.post(
    "/tag-values",
    response_model=TagValue,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "create_tag_value"},
    description="Register a grouped tag (key, value) with a palette color before any workflow uses it. "
    "The label shows a zero workflow count until applied to a workflow.",
    summary="Create tag value",
    responses={
        200: {"description": "Successfully registered tag value"},
        409: {"description": "Tag value already exists"},
        422: {"description": "Invalid key, value, or color"},
    },
)
@base_router.post("/tag-values/", response_model=TagValue, include_in_schema=False)
async def create_tag_value(
    data: TagValueCreate = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagValue:
    analytics.capture("skyvern-oss-tag-value-create")
    try:
        row = await app.DATABASE.tags.register_tag_value(
            organization_id=current_org.organization_id,
            key=data.key,
            value=data.value,
            color=data.color,
        )
    except TagValueAlreadyExists as e:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(e)) from e
    await record_request_audit_event(current_org.organization_id, "tag.create", "tag", f"{row.key}:{row.value}")
    return TagValue(key=row.key, value=row.value, color=row.color, workflow_count=0)


@legacy_base_router.patch("/tag-values/{key}", response_model=TagValue, tags=["agent"], include_in_schema=False)
@legacy_base_router.patch("/tag-values/{key}/", response_model=TagValue, include_in_schema=False)
@base_router.patch(
    "/tag-values/{key}",
    response_model=TagValue,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "update_tag_value"},
    description="Recolor a grouped tag (key, value). The value is supplied in the body so values "
    "containing '/' stay addressable. The new color must be a palette name.",
    summary="Update tag value color",
    responses={
        200: {"description": "Successfully recolored tag value"},
        404: {"description": "Tag value not found"},
        422: {"description": "Invalid palette color"},
    },
)
@base_router.patch("/tag-values/{key}/", response_model=TagValue, include_in_schema=False)
async def update_tag_value(
    key: str = Path(..., description="Tag key (group)", examples=["env"]),
    data: TagValueUpdate = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagValue:
    _validate_path_key(key)
    organization_id = current_org.organization_id
    row = await app.DATABASE.tags.recolor_tag_value(
        organization_id=organization_id,
        key=key,
        value=data.value,
        color=data.color,
    )
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Tag value '{key}:{data.value}' not found",
        )
    await record_request_audit_event(
        organization_id, "tag.update", "tag", f"{row.key}:{row.value}", changed_fields=("color",)
    )
    count = await app.DATABASE.tags.count_active_workflows_for_value(
        organization_id=organization_id, key=row.key, value=row.value
    )
    return TagValue(key=row.key, value=row.value, color=row.color, workflow_count=count)


@legacy_base_router.patch("/tag-values/{key}/rename", response_model=TagValueRenameResponse, include_in_schema=False)
@legacy_base_router.patch("/tag-values/{key}/rename/", response_model=TagValueRenameResponse, include_in_schema=False)
@base_router.patch(
    "/tag-values/{key}/rename",
    response_model=TagValueRenameResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "rename_tag_value"},
    description="Rename a grouped tag (key, value) to (key, new_value). The cascade re-tags every workflow "
    "carrying the old label; the new label inherits the old color. Both values ride in the body so values "
    "containing '/' stay addressable. Rejects with 409 when the new value already exists for the key.",
    summary="Rename tag value",
    responses={
        200: {"description": "Successfully renamed tag value"},
        404: {"description": "Tag value not found"},
        409: {"description": "Target value already exists for this key"},
        422: {"description": "Invalid value"},
    },
)
@base_router.patch("/tag-values/{key}/rename/", response_model=TagValueRenameResponse, include_in_schema=False)
async def rename_tag_value(
    key: str = Path(..., description="Tag key (group)", examples=["env"]),
    data: TagValueRename = Body(...),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagValueRenameResponse:
    analytics.capture("skyvern-oss-tag-value-rename")
    _validate_path_key(key)
    await _require_write_in_every_folder()
    context = _tag_write_context_from_caller(caller)
    try:
        result = await _rename_tag_value_with_retry(
            organization_id=caller.organization.organization_id,
            key=key,
            old_value=data.value,
            new_value=data.new_value,
            context=context,
        )
    except TagValueRenameCollision as e:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(e)) from e
    if result is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Tag value '{key}:{data.value}' not found",
        )
    await record_request_audit_event(
        caller.organization.organization_id,
        "tag.update",
        "tag",
        f"{result.key}:{result.value}",
        changed_fields=("value",),
        related_resource_ids=(f"{key}:{data.value}",),
    )
    return TagValueRenameResponse(
        key=result.key,
        value=result.value,
        color=result.color,
        renamed_workflow_count=result.renamed_workflow_count,
    )


@legacy_base_router.delete("/tag-values/{key}", tags=["agent"], include_in_schema=False)
@legacy_base_router.delete("/tag-values/{key}/", include_in_schema=False)
@base_router.delete(
    "/tag-values/{key}",
    response_model=TagValueDeleteResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "delete_tag_value"},
    description="Soft-delete a grouped tag (key, value) and remove that label from every workflow carrying it "
    "(cascade). The value rides in the body so values containing '/' stay addressable. Returns how many "
    "workflows the label was removed from.",
    summary="Delete tag value",
    responses={
        200: {"description": "Successfully deleted tag value"},
        404: {"description": "Tag value not found"},
    },
)
@base_router.delete("/tag-values/{key}/", response_model=TagValueDeleteResponse, include_in_schema=False)
async def delete_tag_value(
    key: str = Path(..., description="Tag key (group)", examples=["env"]),
    data: TagValueDelete = Body(...),
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> TagValueDeleteResponse:
    analytics.capture("skyvern-oss-tag-value-delete")
    _validate_path_key(key)
    await _require_write_in_every_folder()
    context = _tag_write_context_from_caller(caller)
    organization_id = caller.organization.organization_id
    delete_result = await app.DATABASE.tags.delete_tag_value(
        organization_id=organization_id,
        key=key,
        value=data.value,
        context=context,
    )
    if delete_result is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Tag value '{key}:{data.value}' not found",
        )
    await record_request_audit_event(organization_id, "tag.delete", "tag", f"{key}:{data.value}")
    return TagValueDeleteResponse(
        key=key,
        value=data.value,
        removed_from_workflow_count=delete_result.removed_from_workflow_count,
        removed_from_run_count=delete_result.removed_from_run_count,
        removed_count=delete_result.removed_count,
    )


# Keep in sync with BATCH_TAGS_MAX_WPIDS in the frontend
# useWorkflowTagsBatchQuery hook, which chunks requests to this size.
_BATCH_TAGS_MAX_WPIDS = 200
_BATCH_TAGS_MAX_RUN_IDS = _BATCH_TAGS_MAX_WPIDS


def _parse_batch_wpids(raw: str | None) -> list[str]:
    """Parse the comma-separated wpid list from the GET query string."""
    if not raw:
        return []
    return [token.strip() for token in raw.split(",") if token.strip()]


def _parse_batch_run_ids(raw: str | None) -> list[str]:
    """Parse the comma-separated workflow_run_id list from the GET query string."""
    if not raw:
        return []
    return [token.strip() for token in raw.split(",") if token.strip()]


def _sorted_tag_items(pairs: list[tuple[str | None, str]]) -> list[TagItem]:
    ordered = sorted(pairs, key=lambda kv: (kv[0] is not None, kv[0] or "", kv[1]))
    return [TagItem(key=key, value=value) for key, value in ordered]


def _build_batch_response(
    requested_wpids: list[str], tag_map: dict[str, list[tuple[str | None, str]]]
) -> WorkflowTagsBatchResponse:
    """Echo every requested wpid (empty list if no tags). Each list is sorted
    standalone-first, then by key, then value — the repo SELECT has no ORDER BY."""

    workflow_tags: dict[str, list[TagItem]] = {
        wpid: _sorted_tag_items(tag_map.get(wpid, [])) for wpid in requested_wpids
    }
    return WorkflowTagsBatchResponse(workflow_tags=workflow_tags)


def _build_run_batch_response(
    requested_run_ids: list[str], tag_map: dict[str, list[tuple[str | None, str]]]
) -> RunTagsBatchResponse:
    run_tags: dict[str, list[TagItem]] = {
        run_id: _sorted_tag_items(tag_map.get(run_id, [])) for run_id in requested_run_ids
    }
    return RunTagsBatchResponse(run_tags=run_tags)


async def _resolve_active_batch_wpids(
    requested_wpids: list[str], organization_id: str
) -> dict[str, list[tuple[str | None, str]]]:
    """Return the org-filtered, soft-delete-filtered tag map for the requested
    wpids. Two existence checks bracket the tag read so a workflow soft-deleted
    *between* the lookup and the tag query doesn't leak stale tag values: the
    second check intersects the result keys and drops any wpid that disappeared.
    The residual race window is the gap between the two SELECTs (sub-ms).
    Fully eliminating it would require a JOIN that couples ``TagsRepository``
    to ``WorkflowModel``, which contradicts the Phase 2 boundary decision.

    Costs up to three SELECTs (pre-existence, tag read, post-existence); the
    bracketing existence checks are the safety mechanism — don't collapse them
    to save a query."""
    if not requested_wpids:
        return {}
    active_wpids_pre = await app.DATABASE.workflows.get_existing_permanent_ids(
        workflow_permanent_ids=requested_wpids,
        organization_id=organization_id,
    )
    if not active_wpids_pre:
        return {}
    tag_map = await app.DATABASE.tags.get_active_tags_for_workflows(
        workflow_permanent_ids=list(active_wpids_pre),
        organization_id=organization_id,
    )
    if not tag_map:
        return {}
    active_wpids_post = await app.DATABASE.workflows.get_existing_permanent_ids(
        workflow_permanent_ids=list(tag_map.keys()),
        organization_id=organization_id,
    )
    return {wpid: tags for wpid, tags in tag_map.items() if wpid in active_wpids_post}


async def _resolve_active_batch_run_ids(
    requested_run_ids: list[str], organization_id: str
) -> dict[str, list[tuple[str | None, str]]]:
    if not requested_run_ids:
        return {}
    active_runs_pre = await app.DATABASE.workflow_runs.get_workflow_runs_by_ids(
        workflow_run_ids=requested_run_ids,
        organization_id=organization_id,
    )
    active_run_ids_pre = {run.workflow_run_id for run in active_runs_pre}
    if not active_run_ids_pre:
        return {}
    tag_map = await app.DATABASE.tags.get_active_tags_for_runs(
        workflow_run_ids=list(active_run_ids_pre),
        organization_id=organization_id,
    )
    if not tag_map:
        return {}
    active_runs_post = await app.DATABASE.workflow_runs.get_workflow_runs_by_ids(
        workflow_run_ids=list(tag_map.keys()),
        organization_id=organization_id,
    )
    active_run_ids_post = {run.workflow_run_id for run in active_runs_post}
    return {run_id: tags for run_id, tags in tag_map.items() if run_id in active_run_ids_post}


@legacy_base_router.get(
    "/workflow-tags", response_model=WorkflowTagsBatchResponse, tags=["agent"], include_in_schema=False
)
@legacy_base_router.get("/workflow-tags/", response_model=WorkflowTagsBatchResponse, include_in_schema=False)
@base_router.get(
    "/workflow-tags",
    response_model=WorkflowTagsBatchResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "batch_get_workflow_tags"},
    description="Batch fetch current tags for many workflows. Avoids N+1 on the workflows-list page.",
    summary="Batch get agent tags",
    responses={
        200: {"description": "Successfully retrieved tags"},
        400: {"description": "Too many workflow IDs requested"},
    },
)
@base_router.get("/workflow-tags/", response_model=WorkflowTagsBatchResponse, include_in_schema=False)
async def batch_get_workflow_tags(
    workflow_permanent_ids: str | None = Query(
        None,
        description="Comma-separated workflow permanent IDs",
        examples=["wpid_123,wpid_456"],
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> WorkflowTagsBatchResponse:
    wpids = _parse_batch_wpids(workflow_permanent_ids)
    if len(wpids) > _BATCH_TAGS_MAX_WPIDS:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_BATCH_TAGS_MAX_WPIDS} workflow IDs may be requested at once",
        )
    tag_map = await _resolve_active_batch_wpids(wpids, current_org.organization_id)
    return _build_batch_response(wpids, tag_map)


@legacy_base_router.post(
    "/workflow-tags", response_model=WorkflowTagsBatchResponse, tags=["agent"], include_in_schema=False
)
@legacy_base_router.post("/workflow-tags/", response_model=WorkflowTagsBatchResponse, include_in_schema=False)
@base_router.post(
    "/workflow-tags",
    response_model=WorkflowTagsBatchResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "batch_get_workflow_tags_post"},
    description="Batch fetch current tags for many workflows (POST variant for id lists exceeding URL length).",
    summary="Batch get agent tags (POST)",
    responses={
        200: {"description": "Successfully retrieved tags"},
        400: {"description": "Too many workflow IDs requested"},
    },
)
@base_router.post("/workflow-tags/", response_model=WorkflowTagsBatchResponse, include_in_schema=False)
async def batch_get_workflow_tags_post(
    data: WorkflowTagsBatchRequest = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> WorkflowTagsBatchResponse:
    wpids = [wpid.strip() for wpid in data.workflow_permanent_ids if wpid and wpid.strip()]
    if len(wpids) > _BATCH_TAGS_MAX_WPIDS:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_BATCH_TAGS_MAX_WPIDS} workflow IDs may be requested at once",
        )
    tag_map = await _resolve_active_batch_wpids(wpids, current_org.organization_id)
    return _build_batch_response(wpids, tag_map)


@legacy_base_router.get("/run-tags", response_model=RunTagsBatchResponse, tags=["agent"], include_in_schema=False)
@legacy_base_router.get("/run-tags/", response_model=RunTagsBatchResponse, include_in_schema=False)
@base_router.get(
    "/run-tags",
    response_model=RunTagsBatchResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "batch_get_run_tags"},
    description="Batch fetch current tags for many workflow runs. Avoids N+1 on run-list pages.",
    summary="Batch get run tags",
    responses={
        200: {"description": "Successfully retrieved tags"},
        400: {"description": "Too many workflow run IDs requested"},
    },
)
@base_router.get("/run-tags/", response_model=RunTagsBatchResponse, include_in_schema=False)
async def batch_get_run_tags(
    workflow_run_ids: str | None = Query(
        None,
        description="Comma-separated workflow run IDs",
        examples=["wr_123,wr_456"],
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagsBatchResponse:
    run_ids = _parse_batch_run_ids(workflow_run_ids)
    if len(run_ids) > _BATCH_TAGS_MAX_RUN_IDS:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_BATCH_TAGS_MAX_RUN_IDS} workflow run IDs may be requested at once",
        )
    tag_map = await _resolve_active_batch_run_ids(run_ids, current_org.organization_id)
    return _build_run_batch_response(run_ids, tag_map)


@legacy_base_router.post("/run-tags", response_model=RunTagsBatchResponse, tags=["agent"], include_in_schema=False)
@legacy_base_router.post("/run-tags/", response_model=RunTagsBatchResponse, include_in_schema=False)
@base_router.post(
    "/run-tags",
    response_model=RunTagsBatchResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "batch_get_run_tags_post"},
    description="Batch fetch current tags for many workflow runs (POST variant for id lists exceeding URL length).",
    summary="Batch get run tags (POST)",
    responses={
        200: {"description": "Successfully retrieved tags"},
        400: {"description": "Too many workflow run IDs requested"},
    },
)
@base_router.post("/run-tags/", response_model=RunTagsBatchResponse, include_in_schema=False)
async def batch_get_run_tags_post(
    data: RunTagsBatchRequest = Body(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagsBatchResponse:
    run_ids = [run_id.strip() for run_id in data.workflow_run_ids if run_id and run_id.strip()]
    if len(run_ids) > _BATCH_TAGS_MAX_RUN_IDS:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_BATCH_TAGS_MAX_RUN_IDS} workflow run IDs may be requested at once",
        )
    tag_map = await _resolve_active_batch_run_ids(run_ids, current_org.organization_id)
    return _build_run_batch_response(run_ids, tag_map)


@legacy_base_router.get(
    "/run-tag-suggestions", response_model=RunTagSuggestionsResponse, tags=["agent"], include_in_schema=False
)
@legacy_base_router.get("/run-tag-suggestions/", response_model=RunTagSuggestionsResponse, include_in_schema=False)
@base_router.get(
    "/run-tag-suggestions",
    response_model=RunTagSuggestionsResponse,
    tags=["Tags"],
    openapi_extra={"x-hidden": True, "x-fern-sdk-method-name": "get_run_tag_suggestions"},
    description="List distinct (key, value) pairs ever set on a run for the organization, sourced from the "
    "run-tag event log rather than the tag-key/tag-value registry. Surfaces reserved 'skyvern.*' system keys "
    "(which are never registered) so pickers can offer them alongside user-defined tags.",
    summary="List run tag suggestions",
    responses={200: {"description": "Successfully retrieved run tag suggestions"}},
)
@base_router.get("/run-tag-suggestions/", response_model=RunTagSuggestionsResponse, include_in_schema=False)
async def get_run_tag_suggestions(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _tagging_gate: None = Depends(require_workflow_tagging),
) -> RunTagSuggestionsResponse:
    organization_id = current_org.organization_id
    # Suggestions span every run's tags; a caller with hidden folders gets none rather than another folder's values.
    if await app.AGENT_FUNCTION.accessible_workflow_folder_ids(get_request_principal()) is not None:
        return RunTagSuggestionsResponse(keys=[], values_by_key={}, labels=[])
    pairs = await app.DATABASE.tags.get_run_tag_suggestions(organization_id=organization_id)
    keys: list[str] = []
    values_by_key: dict[str, list[str]] = {}
    labels: list[str] = []
    for key, value in pairs:
        if value is None:
            continue
        if key is None:
            labels.append(value)
            continue
        if key not in values_by_key:
            keys.append(key)
            values_by_key[key] = []
        values_by_key[key].append(value)
    return RunTagSuggestionsResponse(keys=keys, values_by_key=values_by_key, labels=labels)


@legacy_base_router.post(
    "/utilities/curl-to-http",
    tags=["Utilities"],
    openapi_extra={
        "x-fern-sdk-method-name": "convert_curl_to_http",
    },
    description="Convert a curl command to HTTP request parameters",
    summary="Convert curl to HTTP parameters",
    responses={
        200: {"description": "Successfully converted curl command"},
        400: {"description": "Invalid curl command"},
    },
)
@legacy_base_router.post("/utilities/curl-to-http/", include_in_schema=False)
async def convert_curl_to_http(
    request: dict[str, str],
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> dict[str, Any]:
    """
    Convert a curl command to HTTP request parameters.

    This endpoint is useful for converting curl commands to the format
    needed by the HTTP Request workflow block.

    Request body should contain:
    - curl_command: The curl command string to convert

    Returns:
    - method: HTTP method
    - url: The URL
    - headers: Dict of headers
    - body: Request body as dict
    - timeout: Default timeout
    - follow_redirects: Default follow redirects setting
    """
    curl_command = request.get("curl_command")
    if not curl_command:
        raise HTTPException(status_code=400, detail="curl_command is required in the request body")

    try:
        result = curl_to_http_request_block_params(curl_command)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        LOG.error(
            "Failed to convert curl command",
            error_type=type(e).__name__,
            organization_id=current_org.organization_id,
        )
        raise HTTPException(status_code=400, detail=f"Failed to convert curl command: {str(e)}")


async def _enforce_folder_access(action: str, resource: dict[str, object]) -> None:
    await app.AGENT_FUNCTION.enforce_folder_access(get_request_principal(), action, resource)


async def _require_folder_in_org(folder_id: str, organization_id: str) -> None:
    # Checked before folder access so a foreign folder and a missing one get the same answer.
    if await app.DATABASE.folders.get_folder(folder_id, organization_id) is None:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=f"Folder {folder_id} not found")


async def _authorize_definition_references(definition: WorkflowCreateYAMLRequest) -> None:
    # Every run of the saved workflow uses what it names (a seed profile, a Trigger target, a session), so the saver
    # must be able to run each one. Its own folder is checked as workflow.create by the caller.
    await app.AGENT_FUNCTION.enforce_folder_access_for_references(
        get_request_principal(), "workflow.run", definition.model_dump(exclude={"folder_id"})
    )


async def _require_write_in_every_folder() -> None:
    # Org-wide tag cascades rewrite every workflow and run carrying the tag, so the caller must be able to edit
    # workflows in every restricted folder; seeing them is not enough.
    await app.AGENT_FUNCTION.enforce_folder_access_everywhere(get_request_principal(), "workflow.update")


async def _authorize_artifact_read(
    artifact: Artifact, checked_access: set[tuple[str, str, str]] | None = None, *, check_folder: bool = True
) -> None:
    await authorize_artifact_read(artifact, get_request_principal(), checked_access, check_folder=check_folder)


async def _authorize_artifact_list(artifacts: list[Artifact], *, check_folder: bool = True) -> None:
    checked: set[tuple[str | None, ...]] = set()
    checked_access: set[tuple[str, str, str]] = set()
    for artifact in artifacts:
        key = artifact_access_key(artifact)
        if key not in checked:
            await _authorize_artifact_read(artifact, checked_access, check_folder=check_folder)
            checked.add(key)


@base_router.get(
    "/artifacts/{artifact_id}",
    tags=["Artifacts"],
    response_model=Artifact,
    include_in_schema=False,
    openapi_extra={
        "x-fern-sdk-method-name": "get_artifact",
    },
    description="Get an artifact",
    summary="Get an artifact",
    responses={
        200: {"description": "Successfully retrieved artifact"},
        404: {"description": "Artifact not found"},
    },
)
@base_router.get("/artifacts/{artifact_id}/", response_model=Artifact, include_in_schema=False)
async def get_artifact(
    artifact_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Artifact:
    analytics.capture("skyvern-oss-artifact-get")
    artifact = await app.DATABASE.artifacts.get_artifact_by_id(
        artifact_id=artifact_id,
        organization_id=current_org.organization_id,
    )
    if not artifact:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Artifact not found {artifact_id}",
        )
    await _authorize_artifact_read(artifact)
    signed_url = await app.ARTIFACT_MANAGER.get_share_link(artifact)
    artifact.signed_url = signed_url
    await app.ARTIFACT_MANAGER.mark_archived_artifacts([artifact])
    return artifact


_ARTIFACT_CONTENT_TYPES: dict[ArtifactType, str] = {
    ArtifactType.HTML_SCRAPE: "text/html; charset=utf-8",
    ArtifactType.HTML_ACTION: "text/html; charset=utf-8",
    ArtifactType.HTML_PRE_SUBMIT: "text/html; charset=utf-8",
    ArtifactType.LLM_PROMPT: "text/plain; charset=utf-8",
    ArtifactType.VISIBLE_ELEMENTS_TREE_IN_PROMPT: "text/plain; charset=utf-8",
    ArtifactType.BROWSER_CONSOLE_LOG: "text/plain; charset=utf-8",
    ArtifactType.SKYVERN_LOG: "text/plain; charset=utf-8",
    ArtifactType.SCREENSHOT_LLM: "image/png",
    ArtifactType.SCREENSHOT_ACTION: "image/png",
    ArtifactType.SCREENSHOT_FINAL: "image/png",
    ArtifactType.SCREENSHOT_PRE_SUBMIT: "image/png",
    ArtifactType.RECORDING: "video/webm",
    ArtifactType.AUDIO: "audio/webm",
    ArtifactType.SESSION_REPLAY: "video/mp4",
    ArtifactType.DOWNLOAD: "application/octet-stream",
}
_ARTIFACT_CONTENT_TYPE_DEFAULT = "application/json"
_HTML_ARTIFACT_TYPES = frozenset(
    artifact_type
    for artifact_type, content_type in _ARTIFACT_CONTENT_TYPES.items()
    if content_type.startswith("text/html")
)
# Scraped pages are third-party HTML served inline from the API origin; sandbox them so their scripts never run.
_HTML_ARTIFACT_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
_VIDEO_CONTENT_TYPES_BY_EXTENSION = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def _artifact_response_config(artifact: Artifact) -> tuple[str, str]:
    """Return (media_type, Content-Disposition) for the artifact content response.

    DOWNLOAD artifacts use ``attachment`` disposition with the sanitized filename
    so browsers never render user-supplied content inline (SKY-8862). All other
    types keep the historical ``inline`` behaviour.
    """
    raw_name = artifact_filename_from_uri(artifact.uri)
    if artifact.artifact_type in {ArtifactType.RECORDING, ArtifactType.SESSION_REPLAY}:
        _, dot, extension = raw_name.lower().rpartition(".")
        media_type = _VIDEO_CONTENT_TYPES_BY_EXTENSION.get(
            f"{dot}{extension}" if dot else "",
            _ARTIFACT_CONTENT_TYPES.get(artifact.artifact_type, _ARTIFACT_CONTENT_TYPE_DEFAULT),
        )
    else:
        media_type = _ARTIFACT_CONTENT_TYPES.get(artifact.artifact_type, _ARTIFACT_CONTENT_TYPE_DEFAULT)
    if artifact.artifact_type == ArtifactType.DOWNLOAD:
        return media_type, build_attachment_disposition(artifact.download_filename or raw_name)
    if artifact.artifact_type == ArtifactType.RECORDING and artifact.download_filename:
        return media_type, build_attachment_disposition(artifact.download_filename).replace("attachment;", "inline;", 1)
    return media_type, "inline"


_RANGE_UNSATISFIABLE: tuple[int, int] = (-1, -1)


def _parse_range_header(range_header: str | None, content_length: int) -> tuple[int, int] | None:
    """Return one satisfiable byte range, ``_RANGE_UNSATISFIABLE`` when unsatisfiable, or ``None`` when ignored."""
    if not range_header:
        return None
    stripped = range_header.lstrip()
    prefix = "bytes="
    if stripped[: len(prefix)].lower() != prefix:
        return None
    spec = stripped[len(prefix) :].strip()
    # RFC 7233 allows multipart ranges (e.g. "0-100,200-300"); we don't.
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    # byte-pos = 1*DIGIT (ASCII per RFC 5234) — reject negatives, signs, and non-ASCII digits.
    if start_str and not (start_str.isascii() and start_str.isdigit()):
        return None
    if end_str and not (end_str.isascii() and end_str.isdigit()):
        return None
    if start_str == "":
        # Suffix range: "-N" => last N bytes.
        if end_str == "":
            return None
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, content_length - suffix_len)
        end = content_length - 1
    else:
        start = int(start_str)
        end = int(end_str) if end_str else content_length - 1
        if end >= content_length:
            end = content_length - 1
    if start >= content_length or end < start:
        return _RANGE_UNSATISFIABLE
    return (start, end)


def _artifact_content_response_headers(
    *,
    disposition: str,
    is_signed: bool,
    signed_expiry_unix: int | None = None,
) -> dict[str, str]:
    """Response headers for the artifact content endpoint.

    For signed URLs, ``Cache-Control: max-age`` is set to the URL's remaining
    lifetime — derived from the ``expiry`` query parameter rather than the
    global default — so per-org TTL overrides flow through to caches. Caches
    must not retain a body past the URL's own expiry.

    Includes ``X-Content-Type-Options: nosniff`` as defence-in-depth for
    SKY-8862: even if something upstream strips the attachment disposition,
    the browser will not sniff the octet-stream body back into HTML/PDF.
    """
    if is_signed:
        if signed_expiry_unix is not None:
            remaining = max(0, signed_expiry_unix - int(time.time()))
        else:
            remaining = ARTIFACT_URL_EXPIRY_SECONDS
        cache_control = f"private, max-age={remaining}"
    else:
        cache_control = "private, no-cache"
    return {
        "Content-Disposition": disposition,
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
    }


# The most one storage read returns, so a response holds about this much however large the object is.
_ARTIFACT_STREAM_CHUNK_BYTES = 1024 * 1024


class _StoredArtifactResponse(StreamingResponse):
    """Streams a stored artifact and closes its storage read however the response ends, disconnects included."""

    def __init__(self, stream: StoredObjectStream, **kwargs: Any) -> None:
        super().__init__(stream.iter_chunks(_ARTIFACT_STREAM_CHUNK_BYTES), **kwargs)
        self._stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._stream.aclose()


async def _stream_artifact_content(
    storage: StreamingArtifactStorage,
    artifact: Artifact,
    range_header: str | None,
    media_type: str,
    headers: dict[str, str],
) -> Response:
    # A Range header resolves against the stored size exactly as it does against whole bytes, and the read is
    # pinned to the version that was sized; an object replaced in between is sized again.
    for _ in range(2):
        byte_range: tuple[int, int] | None = None
        etag: str | None = None
        content_range: str | None = None
        if range_header:
            version = await storage.stat_artifact(artifact)
            if version is None:
                break
            parsed_range = _parse_range_header(range_header, version.size)
            if parsed_range == _RANGE_UNSATISFIABLE:
                headers["Content-Range"] = f"bytes */{version.size}"
                return Response(status_code=http_status.HTTP_416_RANGE_NOT_SATISFIABLE, headers=headers)
            if parsed_range is not None:
                byte_range, etag = parsed_range, version.etag
                content_range = f"bytes {parsed_range[0]}-{parsed_range[1]}/{version.size}"
        try:
            stream = await storage.open_artifact_stream(artifact, byte_range=byte_range, etag=etag)
        except StoredObjectChangedError:
            continue
        if stream is None:
            break
        headers["Content-Length"] = str(stream.content_length)
        if content_range is None:
            return _StoredArtifactResponse(stream, media_type=media_type, headers=headers)
        headers["Content-Range"] = content_range
        return _StoredArtifactResponse(
            stream, status_code=http_status.HTTP_206_PARTIAL_CONTENT, media_type=media_type, headers=headers
        )
    raise HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail="Artifact content not available",
    )


def _decode_s3_fallback(
    artifact_id: str, keyring: ArtifactHmacKeyring, kid: str | None = None
) -> S3ArtifactFallback | None:
    return decode_s3_artifact_fallback(
        artifact_id,
        uploads_bucket=settings.AWS_S3_BUCKET_UPLOADS,
        artifacts_bucket=settings.AWS_S3_BUCKET_ARTIFACTS,
        environment=settings.ENV,
        kid=kid,
        keyring=keyring,
    )


def _artifact_from_s3_fallback(artifact_id: str, fallback: S3ArtifactFallback) -> Artifact:
    now = datetime.now(UTC)
    return Artifact(
        artifact_id=artifact_id,
        artifact_type=fallback.artifact_type,
        uri=f"s3://{fallback.bucket}/{fallback.key}",
        organization_id=fallback.organization_id,
        browser_session_id=fallback.browser_session_id,
        download_filename=fallback.filename,
        created_at=now,
        modified_at=now,
    )


@base_router.head("/artifacts/{artifact_id}/content", include_in_schema=False)
@base_router.get(
    "/artifacts/{artifact_id}/content",
    tags=["Artifacts"],
    description="Download the raw content of an artifact (supports bundled artifacts).",
    summary="Get artifact content",
    responses={
        200: {
            "description": "Raw artifact content, sent with its own content type (such as image/png or text/plain)",
            "content": {
                "application/json": {"schema": {}},
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            },
        },
        206: {
            "description": "Partial artifact content (Range request)",
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
        },
        403: {"description": "Invalid or expired artifact URL"},
        404: {"description": "Artifact not found or content unavailable"},
        416: {"description": "Range not satisfiable"},
    },
    include_in_schema=True,
)
async def get_artifact_content(
    artifact_id: str,
    request: Request,
    sig: Annotated[str | None, Query(include_in_schema=False)] = None,
    expiry: Annotated[str | None, Query(include_in_schema=False)] = None,
    kid: Annotated[str | None, Query(include_in_schema=False)] = None,
    artifact_name: Annotated[str | None, Query(include_in_schema=False)] = None,
    artifact_type: Annotated[str | None, Query(include_in_schema=False)] = None,
    x_api_key: Annotated[str | None, Header(include_in_schema=False)] = None,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Response:
    artifact = None
    is_fallback = artifact_id.startswith((S3_DOWNLOAD_FALLBACK_PREFIX, S3_SESSION_FALLBACK_PREFIX))

    if sig is not None and expiry is not None and kid is not None:
        # HMAC-signed URL path — no org-level API key required.
        if not settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Artifact URL signing is not configured on this server",
            )
        keyring = parse_keyring(settings.ARTIFACT_CONTENT_HMAC_KEYRING)
        if not verify_artifact_signature(
            artifact_id=artifact_id,
            expiry=expiry,
            kid=kid,
            sig=sig,
            keyring=keyring,
        ):
            # Signature length is the tell that separates a corrupted URL from an expired
            # one: sign_artifact_url always emits exactly 43 base64url characters.
            LOG.warning(
                "Rejected artifact content request with an unverifiable signature",
                artifact_id=None if is_fallback else artifact_id,
                kid=kid,
                expiry=expiry,
                signature_length=len(sig),
            )
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail="Invalid or expired artifact URL",
            )
        if is_fallback:
            fallback = _decode_s3_fallback(artifact_id, keyring, kid)
            if fallback is not None:
                artifact = _artifact_from_s3_fallback(artifact_id, fallback)
        else:
            artifact = await app.DATABASE.artifacts.get_artifact_by_id_no_org(artifact_id=artifact_id)
    elif is_fallback:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="Invalid or expired artifact URL")
    else:
        # Standard org-auth path (existing behaviour).
        current_org = await org_auth_service.get_current_org(
            x_api_key=x_api_key,
            authorization=authorization,
        )
        artifact = await app.DATABASE.artifacts.get_artifact_by_id(
            artifact_id=artifact_id,
            organization_id=current_org.organization_id,
        )

    if not artifact:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Artifact content not available" if is_fallback else f"Artifact not found {artifact_id}",
        )
    is_signed = sig is not None and expiry is not None and kid is not None
    if not is_signed:
        await _authorize_artifact_read(artifact)
    media_type, content_disposition = _artifact_response_config(artifact)
    signed_expiry_unix: int | None = None
    if is_signed and expiry is not None:
        try:
            signed_expiry_unix = int(expiry)
        except ValueError:
            signed_expiry_unix = None
    headers = _artifact_content_response_headers(
        disposition=content_disposition,
        is_signed=is_signed,
        signed_expiry_unix=signed_expiry_unix,
    )
    headers["Accept-Ranges"] = "bytes"
    if artifact.artifact_type in _HTML_ARTIFACT_TYPES:
        headers["Content-Security-Policy"] = _HTML_ARTIFACT_CSP
    storage = app.STORAGE
    if isinstance(storage, StreamingArtifactStorage) and (
        is_fallback or (storage.can_stream_artifact(artifact) and not may_hold_sealed_har(artifact))
    ):
        if request.method == "HEAD":
            version = await storage.stat_artifact(artifact)
            if version is None:
                raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Artifact content not available")
            headers["Content-Length"] = str(version.size)
            return Response(media_type=media_type, headers=headers)
        response = await _stream_artifact_content(storage, artifact, request.headers.get("range"), media_type, headers)
        if not is_signed and response.status_code in (http_status.HTTP_200_OK, http_status.HTTP_206_PARTIAL_CONTENT):
            note_artifact_reads((artifact,))
        return response
    if is_fallback:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Artifact content not available")
    if request.method == "HEAD":
        return Response(status_code=http_status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "GET"})
    content = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
    if content is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Artifact content not available",
        )
    content_length = len(content)
    parsed_range = _parse_range_header(request.headers.get("range"), content_length)
    if parsed_range == _RANGE_UNSATISFIABLE:
        headers["Content-Range"] = f"bytes */{content_length}"
        return Response(
            status_code=http_status.HTTP_416_RANGE_NOT_SATISFIABLE,
            headers=headers,
        )
    if not is_signed:
        note_artifact_reads((artifact,))
    if parsed_range is not None:
        start, end = parsed_range
        headers["Content-Range"] = f"bytes {start}-{end}/{content_length}"
        return Response(
            content=content[start : end + 1],
            media_type=media_type,
            status_code=http_status.HTTP_206_PARTIAL_CONTENT,
            headers=headers,
        )
    return Response(
        content=content,
        media_type=media_type,
        headers=headers,
    )


@base_router.get("/artifacts/{artifact_id}/pages", response_model=FilePages, include_in_schema=False)
@base_router.get("/artifacts/{artifact_id}/pages/", response_model=FilePages, include_in_schema=False)
async def get_artifact_pages(
    request: Request,
    artifact_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    first_page: Annotated[int, Query(ge=1)] = 1,
) -> FilePages:
    artifact = await app.DATABASE.artifacts.get_artifact_by_id(
        artifact_id=artifact_id, organization_id=current_org.organization_id
    )
    if not artifact:
        raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE)
    await _authorize_artifact_read(artifact)
    pages = await cancel_on_disconnect(request, file_pages_service.get_pages(artifact, first_page))
    note_artifact_reads((artifact,))
    return pages


@base_router.get(
    "/artifacts/{artifact_id}/signed-url",
    tags=["Artifacts"],
    response_model=ArtifactSignedUrl,
    description="Mint a fresh short-lived URL for the artifact's content, for use at the point of consumption.",
    summary="Mint a short-lived artifact content URL",
    responses={
        200: {"description": "Freshly minted content URL"},
        404: {"description": "Artifact not found or content unavailable"},
    },
    # Kept out of the public OpenAPI schema until the Fern SDK deliberately adopts it.
    include_in_schema=False,
)
@base_router.get("/artifacts/{artifact_id}/signed-url/", response_model=ArtifactSignedUrl, include_in_schema=False)
async def get_artifact_signed_url(
    artifact_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    kid: Annotated[str | None, Query(include_in_schema=False)] = None,
    workflow_run_block_id: Annotated[str | None, Query(include_in_schema=False)] = None,
) -> ArtifactSignedUrl:
    if artifact_id.startswith(S3_SESSION_FALLBACK_PREFIX) or (
        kid is not None and workflow_run_block_id is not None and artifact_id.startswith(S3_DOWNLOAD_FALLBACK_PREFIX)
    ):
        if not settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail="Artifact signing temporarily unavailable"
            )
        keyring = parse_keyring(settings.ARTIFACT_CONTENT_HMAC_KEYRING)
        content_kid = kid if artifact_id.startswith(S3_DOWNLOAD_FALLBACK_PREFIX) else None
        fallback = _decode_s3_fallback(artifact_id, keyring, content_kid)
        if (
            workflow_run_block_id is not None
            and fallback is not None
            and fallback.organization_id == current_org.organization_id
            and fallback.run_id
        ):
            fallback_signed_url = await app.WORKFLOW_SERVICE.renew_workflow_download_fallback(
                fallback, keyring, workflow_run_block_id
            )
            fallback_expiry = int(parse_qs(urlparse(fallback_signed_url).query)["expiry"][0])
            return ArtifactSignedUrl(
                artifact_id=artifact_id, signed_url=fallback_signed_url, expires_at=fallback_expiry
            )
        if (
            fallback is None
            or fallback.organization_id != current_org.organization_id
            or not fallback.browser_session_id
            or not await app.DATABASE.browser_sessions.get_persistent_browser_session(
                fallback.browser_session_id, current_org.organization_id
            )
        ):
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Artifact content not available")
        await _authorize_artifact_read(_artifact_from_s3_fallback(artifact_id, fallback))
        if not await app.AGENT_FUNCTION.can_access_browser_session_artifacts(
            get_request_principal(), fallback.organization_id, fallback.browser_session_id
        ):
            raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="Artifact access denied")
        fallback_signed_url = sign_s3_artifact_fallback_url(
            settings.SKYVERN_BASE_URL,
            fallback=fallback,
            keyring=keyring,
            expiry_seconds=ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS,
        )
        fallback_expiry = int(parse_qs(urlparse(fallback_signed_url).query)["expiry"][0])
        return ArtifactSignedUrl(artifact_id=artifact_id, signed_url=fallback_signed_url, expires_at=fallback_expiry)
    artifact = await app.DATABASE.artifacts.get_artifact_by_id(
        artifact_id=artifact_id,
        organization_id=current_org.organization_id,
    )
    if not artifact:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Artifact not found {artifact_id}",
        )
    await _authorize_artifact_read(artifact)
    signed_url = await app.ARTIFACT_MANAGER.resolve_share_url(
        artifact,
        expiry_seconds=ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS,
    )
    if not signed_url:
        if settings.SKYVERN_STORAGE_TYPE == "s3cloud" and not settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE, detail="Artifact signing temporarily unavailable"
            )
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="Artifact content not available",
        )
    expiry_values = parse_qs(urlparse(signed_url).query).get("expiry")
    expires_at = int(expiry_values[0]) if expiry_values else None
    return ArtifactSignedUrl(artifact_id=artifact_id, signed_url=signed_url, expires_at=expires_at)


@base_router.get(
    "/runs/{run_id}/artifacts",
    tags=["Artifacts"],
    response_model=list[Artifact],
    openapi_extra={
        "x-fern-sdk-method-name": "get_run_artifacts",
    },
    description="Get artifacts for a run",
    summary="Get artifacts for a run",
)
@base_router.get("/runs/{run_id}/artifacts/", response_model=list[Artifact], include_in_schema=False)
async def get_run_artifacts(
    run_id: str = Path(..., description="The id of the task run or the workflow run."),
    artifact_type: Annotated[list[ArtifactType] | None, Query()] = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    analytics.capture("skyvern-oss-run-artifacts-get")
    # Get artifacts as a list (not grouped by type)
    artifacts = await app.DATABASE.artifacts.get_artifacts_for_run(
        run_id=run_id,
        organization_id=current_org.organization_id,
        artifact_types=artifact_type,
        group_by_type=False,  # This ensures we get a list, not a dict
    )

    # Ensure we have a list of artifacts (since group_by_type=False, this will always be a list)
    artifacts_list = artifacts if isinstance(artifacts, list) else []

    await _authorize_artifact_list(artifacts_list)
    signed_urls = await app.ARTIFACT_MANAGER.get_share_links_with_bundle_support(artifacts_list)
    for i, artifact in enumerate(artifacts_list):
        artifact.signed_url = signed_urls[i]
    await app.ARTIFACT_MANAGER.mark_archived_artifacts(artifacts_list)
    try:
        await app.DATABASE.artifacts.label_screenshots_with_actions(artifacts_list, current_org.organization_id)
    except Exception:
        LOG.warning("Failed to label run screenshots with their actions", run_id=run_id, exc_info=True)

    return await asyncio.to_thread(lambda: CompactJSONResponse([artifact.model_dump() for artifact in artifacts_list]))


@base_router.post(
    "/runs/{run_id}/retry_webhook",
    tags=["Runs"],
    openapi_extra={
        "x-fern-sdk-method-name": "retry_run_webhook",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": RETRY_RUN_WEBHOOK_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": RETRY_RUN_WEBHOOK_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Retry sending the webhook for a run",
    summary="Replay a run webhook",
    response_model=RunWebhookReplayResponse,
)
@base_router.post("/runs/{run_id}/retry_webhook/", include_in_schema=False)
async def retry_run_webhook(
    run_id: str = Path(..., description="The id of the task run or the workflow run.", examples=["tsk_123", "wr_123"]),
    request: RetryRunWebhookRequest | None = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> RunWebhookReplayResponse:
    analytics.capture("skyvern-oss-agent-run-retry-webhook")
    return await run_service.retry_run_webhook(
        run_id,
        organization_id=current_org.organization_id,
        api_key=x_api_key,
        webhook_url=request.webhook_url if request else None,
        principal=get_request_principal(),
    )


@base_router.get(
    "/runs/{run_id}/timeline",
    tags=["Runs"],
    response_model=list[WorkflowRunTimeline],
    openapi_extra={
        "x-fern-sdk-method-name": "get_run_timeline",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": GET_RUN_TIMELINE_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": GET_RUN_TIMELINE_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Get timeline for a run (workflow run or task_v2 run)",
    summary="Get run timeline",
    responses={
        200: {"description": "Successfully retrieved run timeline"},
        404: {"description": "Run not found"},
        400: {"description": "Timeline not available for this run type"},
    },
)
@base_router.get(
    "/runs/{run_id}/timeline/",
    response_model=list[WorkflowRunTimeline],
    include_in_schema=False,
)
async def get_run_timeline(
    run_id: str = Path(
        ..., description="The id of the workflow run or task_v2 run.", examples=["wr_123", "tsk_v2_123"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> list[WorkflowRunTimeline]:
    analytics.capture("skyvern-oss-run-timeline-get")
    cap_output_values = caps_run_response_values(x_user_agent)
    organization_id = current_org.organization_id

    run = await app.DATABASE.tasks.get_run(run_id, organization_id=organization_id)
    if not run:
        # A task v2's own workflow run has no task_runs row.
        task_v2 = await app.DATABASE.observer.get_task_v2_by_workflow_run_id(run_id, organization_id=organization_id)
        if not task_v2:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"Run not found {run_id}",
            )
        return await _flatten_workflow_run_timeline(
            organization_id, run_id, cap_output_values=cap_output_values, task_v2=task_v2
        )

    # task_runs alone decides the run type; the run's own row is not re-read, so an orphaned task_runs row
    # gets the timeline builder's answer (an empty list for a workflow run) or the 400, not a 404.
    if run.task_run_type == RunType.workflow_run:
        return await _flatten_workflow_run_timeline(organization_id, run_id, cap_output_values=cap_output_values)

    if run.task_run_type == RunType.task_v2:
        task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id=run_id, organization_id=organization_id)
        if not task_v2:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"Task v2 not found {run_id}",
            )

        if not task_v2.workflow_run_id:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"Task v2 {run_id} has no associated workflow run",
            )

        return await _flatten_workflow_run_timeline(
            organization_id, task_v2.workflow_run_id, cap_output_values=cap_output_values, task_v2=task_v2
        )

    raise HTTPException(
        status_code=http_status.HTTP_400_BAD_REQUEST,
        detail=f"Timeline not available for run type {run.task_run_type}",
    )


@base_router.post(
    "/run/workflows/blocks",
    include_in_schema=False,
    response_model=BlockRunResponse,
)
async def run_block(
    request: Request,
    background_tasks: BackgroundTasks,
    block_run_request: BlockRunRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
    user_id: str = Depends(org_auth_service.get_current_user_id),
    # user_id is not checked against the api-key org; attribution only records verified members.
    created_by: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    template: bool = Query(False),
    x_api_key: Annotated[str | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> BlockRunResponse:
    """Run workflow-editor debugger blocks and return the workflow run ID.

    This is intentionally UI-only: ``get_current_user_id`` preserves per-user
    output continuity and maps the self-hosted UI's API key to its organization user.
    """

    # NOTE(jdo): if you're running debugger locally, and you want to see the
    # block runs happening (no temporal; no pbs), then uncomment these two
    # lines; that'll make the block run happen in a new local browser instance.
    # LOG.critical("REMOVING BROWSER SESSION ID")
    # block_run_request.browser_session_id = None

    try:
        await block_service.validate_block_labels(
            workflow_permanent_id=block_run_request.workflow_id,
            organization_id=organization.organization_id,
            block_labels=block_run_request.block_labels,
        )

        block_trigger_type = workflow_run_trigger_type_from_user_agent(x_user_agent)

        def create_block_run(workflow_run_id: str | None = None) -> Awaitable[WorkflowRun]:
            return block_service.ensure_workflow_run(
                organization=organization,
                template=template,
                workflow_permanent_id=block_run_request.workflow_id,
                block_run_request=block_run_request,
                trigger_type=block_trigger_type,
                created_by=created_by,
                workflow_run_id=workflow_run_id,
            )

        if block_run_request.desktop_machine_id is not None:
            if template:
                # The machine path loads the organization's own workflow, not the template.
                raise HTTPException(status_code=400, detail="A template block run cannot target a desktop machine.")
            workflow_run = await app.AGENT_FUNCTION.start_desktop_targeted_workflow_run(
                organization_id=organization.organization_id,
                desktop_machine_id=block_run_request.desktop_machine_id,
                workflow_run_request=block_run_request,
                create=create_block_run,
                started_by="editor_block_run",
            )
        elif block_run_request.browser_session_id and not template:

            async def drives_desktop() -> bool:
                workflow = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
                    block_run_request.workflow_id, organization_id=organization.organization_id
                )
                selected = get_all_blocks(run_selection_blocks(workflow, block_run_request.block_labels))
                return any(isinstance(block, ComputerUseBlock) for block in selected)

            workflow_run = await app.AGENT_FUNCTION.start_browser_session_run(
                organization_id=organization.organization_id,
                browser_session_id=block_run_request.browser_session_id,
                drives_desktop=drives_desktop,
                create=create_block_run,
            )
        else:
            workflow_run = await create_block_run()

        browser_session_id = workflow_run.browser_session_id

        await block_service.execute_blocks(
            request=request,
            background_tasks=background_tasks,
            api_key=x_api_key or "",
            block_labels=block_run_request.block_labels,
            workflow_id=block_run_request.workflow_id,
            workflow_run_id=workflow_run.workflow_run_id,
            workflow_permanent_id=workflow_run.workflow_permanent_id,
            organization=organization,
            user_id=user_id,
            browser_session_id=browser_session_id,
            debug_session_id=block_run_request.debug_session_id,
            block_outputs=block_run_request.block_outputs,
        )
    except (SkyvernHTTPException, HTTPException):
        raise
    except Exception:
        LOG.exception(
            "Unexpected error running blocks",
            workflow_id=block_run_request.workflow_id,
            organization_id=organization.organization_id,
            debug_session_id=block_run_request.debug_session_id,
            block_label_count=len(block_run_request.block_labels),
        )
        raise

    response = BlockRunResponse(
        block_labels=block_run_request.block_labels,
        run_id=workflow_run.workflow_run_id,
        run_type=RunType.workflow_run,
        status=str(workflow_run.status_for_reads),
        output=None,
        failure_reason=workflow_run.failure_reason,
        created_at=workflow_run.created_at,
        modified_at=workflow_run.modified_at,
        # Echo the effective persisted engine (an omitted browser_type inherits the workflow default at
        # setup) without mutating the caller's input model, so the response matches the launched engine
        # instead of reporting the request's null.
        run_request=block_run_request.model_copy(update={"browser_type": read_browser_type(workflow_run)}),
        downloaded_files=None,
        recording_url=None,
        browser_session_id=workflow_run.browser_session_id,
        app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{workflow_run.workflow_run_id}",
    )
    await _redact_browser_session_addresses([response], organization.organization_id)
    return response


################# Legacy Endpoints #################
@legacy_base_router.get(
    "/heartbeat",
    tags=["server"],
    openapi_extra={
        "x-fern-sdk-method-name": "heartbeat",
    },
)
@legacy_base_router.get("/heartbeat/", include_in_schema=False)
async def heartbeat() -> Response:
    """
    Check if the server is running.
    """
    return Response(content="Server is running.", status_code=200, headers={"X-Skyvern-API-Version": __version__})


@legacy_base_router.get(
    "/version",
    tags=["server"],
    include_in_schema=False,
)
@legacy_base_router.get("/version/", include_in_schema=False)
@base_router.get(
    "/version",
    tags=["Server"],
    summary="Get server version",
    description="Returns the current Skyvern server version (git SHA for official builds).",
    responses={200: {"description": "Current server version"}},
    openapi_extra={"x-fern-sdk-method-name": "get_version"},
)
@base_router.get("/version/", include_in_schema=False)
async def get_version() -> dict[str, str]:
    """
    Get the current server version.
    """
    return {"version": get_oss_version()}


@legacy_base_router.get(
    "/models",
    tags=["agent"],
    openapi_extra={},
)
@legacy_base_router.get("/models/", include_in_schema=False)
async def models(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> ModelsResponse:
    """
    Get a list of available models.
    """
    return ModelsResponse(models=await available_model_labels(current_org))


async def available_models(org: Organization) -> dict[str, dict[str, str]]:
    """The model names the block model selector offers this organization, each with its llm_key and label."""
    await load_custom_llm_configs_for_organization(app.DATABASE, org.organization_id)
    mapping = SettingsManager.get_settings().get_model_name_to_llm_key(organization_id=org.organization_id)
    us_only = bool(us_only_default_llm_key(org.default_llm_key, org.default_secondary_llm_key))
    return {
        k: v
        for k, v in mapping.items()
        if "anthropic" not in k.lower()
        and LLMConfigRegistry.is_registered(v["llm_key"])
        and LLMConfigRegistry.is_us_only(v["llm_key"]) == us_only
    }


async def available_model_labels(org: Organization) -> dict[str, str]:
    return {name: entry["label"] for name, entry in (await available_models(org)).items()}


@legacy_base_router.post(
    "/tasks",
    tags=["agent"],
    response_model=CreateTaskResponse,
    openapi_extra={
        "x-fern-sdk-method-name": "run_task_v1",
    },
)
@legacy_base_router.post(
    "/tasks/",
    response_model=CreateTaskResponse,
    include_in_schema=False,
)
@legacy_base_router.post(
    "/otp-bound/tasks", response_model=CreateTaskResponse, include_in_schema=False, dependencies=[OTP_BOUND_ROUTE]
)
@legacy_base_router.post(
    "/otp-bound/tasks/", response_model=CreateTaskResponse, include_in_schema=False, dependencies=[OTP_BOUND_ROUTE]
)
async def run_task_v1(
    request: Request,
    background_tasks: BackgroundTasks,
    task: TaskRequest,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    x_api_key: Annotated[str | None, Header()] = None,
    x_max_steps_override: Annotated[int | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> CreateTaskResponse:
    _require_unambiguous_otp_admission(request, task.otp_request_id)
    _require_strict_local_browser_inputs(task, task.otp_request_id)
    current_org = caller.organization
    analytics.capture("skyvern-oss-agent-task-create", data={"url": task.url})
    await PermissionCheckerFactory.get_instance().check(current_org, browser_session_id=task.browser_session_id)
    await app.RATE_LIMITER.rate_limit_submit_run(current_org.organization_id)
    # Legacy TaskRequest has no engine field; CUA engine selection goes through /run/tasks.
    await _validate_enterprise_gated_task_run_features(
        organization_id=current_org.organization_id,
        model=task.model,
    )

    try:
        created_task, _ = await task_v1_service.run_task(
            task=task,
            organization=current_org,
            x_max_steps_override=x_max_steps_override,
            x_api_key=x_api_key,
            request=request,
            background_tasks=background_tasks,
        )
    except task_v1_service.InvalidTaskV1ModelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _schedule_task_run_created(
        background_tasks,
        organization_id=current_org.organization_id,
        run_id=created_task.task_id,
        run_type=RunType.task_v1,
        caller_type=caller.caller_type,
    )
    return CreateTaskResponse(task_id=created_task.task_id)


@dataclass(frozen=True)
class TaskListFilters:
    """The task filters shared by GET /tasks and GET /tasks/export, named as the repository's get_tasks takes them."""

    task_status: list[TaskStatus] | None
    workflow_run_id: str | None
    only_standalone_tasks: bool
    application: str | None
    order_by_column: OrderBy
    order: SortDirection


def task_list_filters(
    task_status: Annotated[list[TaskStatus] | None, Query()] = None,
    workflow_run_id: Annotated[str | None, Query()] = None,
    only_standalone_tasks: bool = Query(False),
    application: Annotated[str | None, Query()] = None,
    sort: OrderBy = Query(OrderBy.created_at),
    order: SortDirection = Query(SortDirection.desc),
) -> TaskListFilters:
    if only_standalone_tasks and workflow_run_id:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="only_standalone_tasks and workflow_run_id cannot be used together",
        )
    return TaskListFilters(
        task_status=sorted(task_status) if task_status else None,
        workflow_run_id=workflow_run_id,
        only_standalone_tasks=only_standalone_tasks,
        application=application,
        order_by_column=sort,
        order=order,
    )


_TASK_CURSOR_MAX_LENGTH = 1024
# A client can edit a decoded cursor, and a NUL or lone surrogate in the id would fail in the driver as a 500.
_CURSOR_TASK_ID_PATTERN = re.compile(r"tsk_[A-Za-z0-9_]+")
TASK_NEXT_CURSOR_HEADER = "X-Next-Cursor"


def _task_cursor_scope(organization_id: str, filters: TaskListFilters) -> str:
    # The positional layout is the cursor wire format; changing it rejects every cursor already handed out.
    scope = [
        organization_id,
        filters.order_by_column,
        filters.order,
        filters.task_status or [],
        filters.workflow_run_id,
        filters.only_standalone_tasks,
        filters.application,
    ]
    return calculate_sha256(json.dumps(scope))[:16]


def _task_keyset_position(task: Task, sort: OrderBy) -> tuple[datetime, str]:
    sort_value = task.created_at if sort == OrderBy.created_at else task.modified_at
    if sort_value.tzinfo is not None:
        sort_value = sort_value.astimezone(UTC).replace(tzinfo=None)
    return sort_value, task.task_id


def _encode_task_cursor(scope: str, task: Task, sort: OrderBy) -> str:
    sort_value, task_id = _task_keyset_position(task, sort)
    payload = json.dumps({"scope": scope, "after": [sort_value.isoformat(), task_id]}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_task_cursor(cursor: str, scope: str) -> tuple[datetime, str] | None:
    if cursor == "":
        return None
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        cursor_scope = decoded["scope"]
        sort_value_raw, task_id = decoded["after"]
        if not isinstance(sort_value_raw, str) or not isinstance(task_id, str):
            raise ValueError
        if not _CURSOR_TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError
        sort_value = datetime.fromisoformat(sort_value_raw)
        if sort_value.tzinfo is not None:
            raise ValueError
    except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="Invalid cursor") from exc
    if cursor_scope != scope:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="cursor was issued for a different organization, sort, order or filters; restart with cursor=''",
        )
    return sort_value, task_id


TASK_EXPORT_BATCH_SIZE = 500


def _ndjson_line(content: Any) -> bytes:
    line = dumps_compact_json(content)
    # The encoder leaves U+2028, U+2029 and U+0085 raw, and str.splitlines() splits on them. They can only occur inside
    # JSON strings, so escaping them keeps each record on one line for any line reader.
    return (
        line.replace(b"\xe2\x80\xa8", b"\\u2028").replace(b"\xe2\x80\xa9", b"\\u2029").replace(b"\xc2\x85", b"\\u0085")
        + b"\n"
    )


def _serialize_task_export_batch(tasks: list[TaskResponse]) -> bytes:
    return b"".join(_ndjson_line(task.model_dump()) for task in tasks)


# Registered before /tasks/{task_id}, which would otherwise match "export" as a task id.
@legacy_base_router.get("/tasks/export", tags=["agent"])
@legacy_base_router.get("/tasks/export/", include_in_schema=False)
async def export_tasks(
    filters: Annotated[TaskListFilters, Depends(task_list_filters)],
    current_org: Organization = Depends(org_auth_service.get_current_org),
    cursor: str | None = Query(None, max_length=_TASK_CURSOR_MAX_LENGTH),
) -> StreamingResponse:
    """
    Stream every task matching the GET /tasks filters as newline-delimited JSON, one task per line.

    After each full batch a {"cursor": "..."} line marks a checkpoint, and the stream ends with
    {"export_complete": true, "task_count": N}. A stream without that last line was cut off: drop the task lines after
    its last checkpoint and resume by passing that cursor back. Cursors from GET /tasks with the same filters also work.
    Each batch is a fresh query, so an export is not a snapshot: with sort=modified_at or a task_status filter, a task
    that changes during the export (or before a resume) can be skipped or written twice.
    """
    analytics.capture("skyvern-oss-agent-tasks-export")
    organization_id = current_org.organization_id
    principal = get_request_principal()
    scope = _task_cursor_scope(organization_id, filters)
    start_after = _decode_task_cursor(cursor or "", scope)

    async def batches() -> AsyncIterator[bytes]:
        after = start_after
        task_count = 0
        child_access_cache: ChildRunArtifactCache = {}
        while True:
            tasks = await app.DATABASE.tasks.get_tasks(
                page_size=TASK_EXPORT_BATCH_SIZE,
                organization_id=organization_id,
                keyset=True,
                after=after,
                **asdict(filters),
            )
            if tasks:
                task_count += len(tasks)
                await _redact_browser_session_addresses(tasks, organization_id)
                with cache_child_run_artifact_access(child_access_cache):
                    responses = await _task_list_responses(tasks, organization_id, principal)
                yield await asyncio.to_thread(_serialize_task_export_batch, responses)
            if len(tasks) < TASK_EXPORT_BATCH_SIZE:
                yield _ndjson_line({"export_complete": True, "task_count": task_count})
                return
            after = _task_keyset_position(tasks[-1], filters.order_by_column)
            yield _ndjson_line({"cursor": _encode_task_cursor(scope, tasks[-1], filters.order_by_column)})

    return StreamingResponse(batches(), media_type="application/x-ndjson")


@legacy_base_router.get(
    "/tasks/{task_id}",
    tags=["agent"],
    response_model=TaskResponse,
    openapi_extra={
        "x-fern-sdk-method-name": "get_task_v1",
    },
)
@legacy_base_router.get("/tasks/{task_id}/", response_model=TaskResponse, include_in_schema=False)
async def get_task_v1(
    task_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> TaskResponse:
    analytics.capture("skyvern-oss-agent-task-get")
    with browser_session_artifact_read(get_request_principal()):
        task_response = await task_v1_service.get_task_v1_response(
            task_id=task_id, organization_id=current_org.organization_id
        )
    if caps_run_response_values(x_user_agent):
        task_response = capped_task_v1_response(task_response)
    await _redact_browser_session_addresses([task_response], current_org.organization_id)
    return task_response


@legacy_base_router.post(
    "/tasks/{task_id}/cancel",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "cancel_task",
    },
)
@legacy_base_router.post("/tasks/{task_id}/cancel/", include_in_schema=False)
async def cancel_task(
    task_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    analytics.capture("skyvern-oss-agent-task-get")
    task_obj = await app.DATABASE.tasks.get_task(task_id, organization_id=current_org.organization_id)
    if not task_obj:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Task not found {task_id}",
        )

    async def _cancel_task() -> None:
        task, _ = await app.agent.update_task_for_cancel(task_obj, audit_actor=get_request_principal())
        # Retry the webhook after the status transition has been audited.
        await app.agent.execute_task_webhook(task=task, api_key=x_api_key)

    completion = asyncio.create_task(_cancel_task())
    try:
        await asyncio.shield(completion)
    except asyncio.CancelledError:
        await asyncio.shield(completion)
        raise


async def _cancel_workflow_run(
    workflow_run_id: str,
    organization_id: str,
    x_api_key: str | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> None:
    workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )

    if not workflow_run:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow run not found {workflow_run_id}",
        )

    # Looked up first, because the worker closes the step once its browser or its run is gone.
    approval = (
        await get_open_approval(workflow_run_id, organization_id)
        if workflow_run.status == WorkflowRunStatus.paused
        else None
    )

    # A caller's registered browser is freed only by the worker's own release, so no new run can drive it while
    # the canceled worker is still attached.
    if workflow_run.browser_session_id and not is_external_cdp_session(
        await app.DATABASE.browser_sessions.get_persistent_browser_session(
            workflow_run.browser_session_id, organization_id
        )
    ):
        await app.PERSISTENT_SESSIONS_MANAGER.release_browser_session(
            workflow_run.browser_session_id,
            organization_id,
            expected_runnable_id=workflow_run.workflow_run_id,
        )

    completion = asyncio.create_task(
        run_service.cancel_workflow_run(
            workflow_run_id,
            organization_id=organization_id,
            api_key=x_api_key,
            audit_actor=audit_actor,
        )
    )
    try:
        await asyncio.shield(completion)
    except asyncio.CancelledError:
        await asyncio.shield(completion)
        raise
    await record_answer(approval, organization_id, audit_actor)


async def _continue_workflow_run(workflow_run_id: str, organization_id: str) -> None:
    workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        status=WorkflowRunStatus.paused,
    )

    if not workflow_run:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow run not found {workflow_run_id}",
        )

    # Read before the run goes on, because its next step can be an approval too.
    approval = await get_open_approval(workflow_run_id, organization_id)
    await app.WORKFLOW_SERVICE.mark_workflow_run_as_running(workflow_run_id)
    await record_answer(approval, organization_id, get_request_principal())


def _workflow_run_request_from_workflow_request(
    *,
    workflow_id: str,
    title: str | None,
    workflow_request: WorkflowRequestBody,
) -> WorkflowRunRequest:
    return WorkflowRunRequest.model_validate(
        {
            "workflow_id": workflow_id,
            "title": title,
            "parameters": workflow_request.data,
            "proxy_location": workflow_request.proxy_location,
            "webhook_url": workflow_request.webhook_callback_url,
            "totp_url": workflow_request.totp_verification_url,
            "totp_identifier": workflow_request.totp_identifier,
            "browser_session_id": workflow_request.browser_session_id,
            "browser_profile_id": workflow_request.browser_profile_id,
            "start_fresh_browser": workflow_request.start_fresh_browser,
            "max_screenshot_scrolls": workflow_request.max_screenshot_scrolls,
            "max_elapsed_time_minutes": getattr(workflow_request, "max_elapsed_time_minutes", None),
            "extra_http_headers": workflow_request.extra_http_headers,
            "cdp_connect_headers": workflow_request.cdp_connect_headers,
            "browser_address": workflow_request.browser_address,
            "run_with": workflow_request.run_with,
            "ai_fallback": workflow_request.ai_fallback,
            "browser_type": read_browser_type(workflow_request),
            "run_metadata": workflow_request.run_metadata,
            "otp_request_id": workflow_request.otp_request_id,
        },
        context={
            BROWSER_ADDRESS_SERVER_ASSIGNED_CONTEXT_KEY: True,
            BROWSER_SESSION_SERVER_ASSIGNED_CONTEXT_KEY: True,
        },
    )


def _user_writable_run_metadata(run_metadata: dict[str, str] | None) -> dict[str, str] | None:
    if not run_metadata:
        return None

    filtered = {key: value for key, value in run_metadata.items() if not is_reserved_tag_key(key)}
    return filtered or None


@base_router.post(
    "/workflows/runs/{workflow_run_id}/retry",
    tags=["Runs"],
    response_model=WorkflowRunResponse,
    openapi_extra={
        "x-fern-sdk-method-name": "retry_workflow_run",
    },
    description="Retry a workflow run using the original run parameters.",
    summary="Retry a run",
    responses={
        200: {"description": "Successfully retried workflow run"},
        400: {"description": "Workflow run is not retryable"},
        404: {"description": "Workflow run not found"},
        503: OPENAPI_SHED_RESPONSE,
    },
)
@base_router.post("/workflows/runs/{workflow_run_id}/retry/", include_in_schema=False)
@base_router.post(
    "/otp-bound/workflows/runs/{workflow_run_id}/retry", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE]
)
@base_router.post(
    "/otp-bound/workflows/runs/{workflow_run_id}/retry/", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE]
)
async def retry_workflow_run(
    request: Request,
    background_tasks: BackgroundTasks,
    workflow_run_id: str = Path(..., description="The id of the workflow run to retry.", examples=["wr_123"]),
    otp_request_id: Annotated[
        str | None,
        Body(
            embed=True,
            min_length=1,
            max_length=255,
            pattern=r"^otpr_[A-Za-z0-9_-]+$",
        ),
    ] = None,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_api_key: Annotated[str | None, Header()] = None,
    x_max_steps_override: Annotated[int | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> WorkflowRunResponse:
    analytics.capture("skyvern-oss-agent-workflow-run-retry")
    current_org = caller.organization
    original_workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=current_org.organization_id,
    )

    if not original_workflow_run:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow run not found {workflow_run_id}",
        )

    if not original_workflow_run.status.is_final():
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Only terminal workflow runs can be retried",
        )
    guarded_retry = is_otp_bound_route(request)
    if guarded_retry and otp_request_id is None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="otp_request_id is required on the otp-bound retry endpoint",
        )
    if not guarded_retry and otp_request_id is not None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="otp_request_id is accepted only on the otp-bound retry endpoint",
        )
    original_otp_request_id = original_workflow_run.otp_request_id
    if original_otp_request_id is not None and not guarded_retry:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="A strict OTP-bound run must use the otp-bound retry endpoint with a fresh otp_request_id",
        )
    if guarded_retry and otp_request_id == original_otp_request_id:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="A manual OTP-bound retry requires a fresh otp_request_id",
        )
    if guarded_retry:
        _require_unambiguous_otp_admission(request, otp_request_id)

    refusal = await app.AGENT_FUNCTION.get_workflow_run_retry_refusal(original_workflow_run)
    if refusal is not None:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=refusal)

    is_block_scoped_run = await app.AGENT_FUNCTION.is_block_scoped_workflow_run(original_workflow_run)
    if not is_block_scoped_run:
        is_block_scoped_run = await app.DATABASE.debug.has_block_run_for_workflow_run(
            organization_id=current_org.organization_id,
            workflow_run_id=original_workflow_run.workflow_run_id,
        )
    if is_block_scoped_run:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Block-scoped workflow runs cannot be retried with this endpoint",
        )

    await PermissionCheckerFactory.get_instance().check(
        current_org, browser_session_id=original_workflow_run.browser_session_id
    )
    await app.RATE_LIMITER.rate_limit_submit_run(current_org.organization_id)

    try:
        original_workflow = await app.WORKFLOW_SERVICE.get_workflow(
            workflow_id=original_workflow_run.workflow_id,
            organization_id=None,
        )
    except WorkflowNotFound as e:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Workflow not found for run {workflow_run_id}",
        ) from e

    template = original_workflow.organization_id != current_org.organization_id
    original_workflow_run_parameter_tuples = await app.DATABASE.workflow_runs.get_workflow_run_parameters(
        workflow_run_id=original_workflow_run.workflow_run_id,
    )
    original_workflow_run_parameters = {
        workflow_parameter.key: workflow_run_parameter.value
        for workflow_parameter, workflow_run_parameter in original_workflow_run_parameter_tuples
    }
    if SCRUBBED_VALUE in original_workflow_run_parameters.values():
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="The inputs of this run have been removed, so it can't be retried. Start a new run instead.",
        )
    # If the tags can't be read, every input counts as filled by an event.
    original_tags = {EVENT_INPUTS_RUN_TAG_KEY: EVERY_INPUT}
    try:
        original_tags = await app.DATABASE.tags.get_active_grouped_tags_for_run(
            workflow_run_id=original_workflow_run.workflow_run_id,
            organization_id=current_org.organization_id,
        )
    except Exception:
        LOG.warning(
            "Failed to fetch workflow run tags for retry; continuing without metadata",
            workflow_run_id=original_workflow_run.workflow_run_id,
            organization_id=current_org.organization_id,
            exc_info=True,
        )
    legacy_workflow_request = workflow_service.workflow_request_body_from_existing_run(
        workflow_run=original_workflow_run,
        parameters=original_workflow_run_parameters,
        run_metadata=_user_writable_run_metadata(original_tags),
    )
    if guarded_retry:
        legacy_workflow_request.otp_request_id = otp_request_id
        _require_strict_local_browser_inputs(legacy_workflow_request, legacy_workflow_request.otp_request_id)

    context = skyvern_context.ensure_context()
    original_trigger_type = getattr(original_workflow_run, "trigger_type", None)
    trigger_type = (
        original_trigger_type
        if is_recipe_billing_workflow_run_trigger_type(original_trigger_type)
        else workflow_run_trigger_type_from_user_agent(x_user_agent)
    )
    async with run_submission_slot(current_org.organization_id):
        try:
            workflow_run = await workflow_service.run_workflow(
                workflow_id=original_workflow_run.workflow_permanent_id,
                organization=current_org,
                workflow_request=legacy_workflow_request,
                template=template,
                version=original_workflow.version,
                max_steps=x_max_steps_override,
                api_key=x_api_key,
                request_id=context.request_id,
                request=request,
                background_tasks=background_tasks,
                trigger_type=trigger_type,
                ignore_inherited_workflow_system_prompt=original_workflow_run.ignore_inherited_workflow_system_prompt,
                tag_write_context=_tag_write_context_from_caller(caller),
                created_by=user_id,
                # What a parent run passed on can come from a page, and the new run has no parent to tell so.
                event_inputs=EVERY_INPUT
                if original_workflow_run.parent_workflow_run_id
                else event_inputs_of_run(original_tags, original_trigger_type),
            )
        except MissingBrowserAddressError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except OTPRequestAlreadyBoundError as e:
            raise HTTPException(status_code=409, detail="otp_request_id is already bound to another run") from e
    background_tasks.add_task(
        app.AGENT_FUNCTION.on_run_created,
        organization_id=current_org.organization_id,
        run_id=workflow_run.workflow_run_id,
        run_type=RunType.workflow_run,
        caller_type=caller.caller_type,
    )

    if settings.OTEL_ENABLED:
        span = trace.get_current_span()
        if span:
            if workflow_run.workflow_run_id:
                span.set_attribute("workflow_run_id", workflow_run.workflow_run_id)
            if workflow_run.workflow_id:
                span.set_attribute("workflow_id", workflow_run.workflow_id)

    workflow_run_request_hydrated = _workflow_run_request_from_workflow_request(
        workflow_id=original_workflow_run.workflow_permanent_id,
        title=original_workflow.title,
        workflow_request=legacy_workflow_request.model_copy(
            update={"data": secret_masked_run_parameters(original_workflow_run_parameter_tuples)}
        ),
    )

    response = WorkflowRunResponse(
        run_id=workflow_run.workflow_run_id,
        run_type=RunType.workflow_run,
        status=str(workflow_run.status_for_reads),
        output=None,
        failure_reason=workflow_run.failure_reason,
        created_at=workflow_run.created_at,
        modified_at=workflow_run.modified_at,
        run_request=workflow_run_request_hydrated,
        downloaded_files=None,
        recording_url=None,
        app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{workflow_run.workflow_run_id}",
        browser_session_id=workflow_run.browser_session_id,
        browser_profile_id=workflow_run.browser_profile_id,
        browser_seed_source=workflow_run.browser_seed_source,
        browser_settings_receipt=workflow_run.browser_settings_receipt,
        run_with=workflow_run.run_with,
        ai_fallback=workflow_run.ai_fallback,
    )
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


@legacy_base_router.post(
    "/workflows/runs/{workflow_run_id}/cancel",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "cancel_workflow_run",
    },
)
@legacy_base_router.post("/workflows/runs/{workflow_run_id}/cancel/", include_in_schema=False)
async def cancel_workflow_run(
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    await _cancel_workflow_run(
        workflow_run_id, current_org.organization_id, x_api_key, audit_actor=get_request_principal()
    )


@base_router.post(
    "/workflows/runs/{workflow_run_id}/continue",
    include_in_schema=False,
)
@base_router.post("/workflows/runs/{workflow_run_id}/continue/", include_in_schema=False)
async def continue_workflow_run(
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    await _continue_workflow_run(workflow_run_id, current_org.organization_id)


@legacy_base_router.post(
    "/runs/{browser_session_id}/workflow_run/{workflow_run_id}/cancel/",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "cancel_workflow_run",
    },
)
@legacy_base_router.post("/runs/{browser_session_id}/workflow_run/{workflow_run_id}/cancel/", include_in_schema=False)
async def cancel_persistent_browser_session_workflow_run(
    workflow_run_id: str,
    browser_session_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    await _cancel_workflow_run(
        workflow_run_id, current_org.organization_id, x_api_key, audit_actor=get_request_principal()
    )


@legacy_base_router.post(
    "/tasks/{task_id}/retry_webhook",
    tags=["agent"],
    response_model=TaskResponse,
    openapi_extra={
        "x-fern-sdk-method-name": "retry_webhook",
    },
)
@legacy_base_router.post(
    "/tasks/{task_id}/retry_webhook/",
    response_model=TaskResponse,
    include_in_schema=False,
)
async def retry_webhook(
    task_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_api_key: Annotated[str | None, Header()] = None,
) -> TaskResponse:
    analytics.capture("skyvern-oss-agent-task-retry-webhook")
    task_obj = await app.DATABASE.tasks.get_task(task_id, organization_id=current_org.organization_id)
    if not task_obj:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Task not found {task_id}",
        )

    # get latest step
    latest_step = await app.DATABASE.tasks.get_latest_step(task_id, organization_id=current_org.organization_id)
    if not latest_step:
        with browser_session_artifact_read(get_request_principal()):
            response = await app.agent.build_task_response(task=task_obj)
        await _redact_browser_session_addresses([response], current_org.organization_id)
        return response

    # retry the webhook (single-shot - manual replay is itself the retry)
    with browser_session_artifact_read(get_request_principal()):
        await app.agent.execute_task_webhook(task=task_obj, api_key=x_api_key, enable_retries=False)
        response = await app.agent.build_task_response(task=task_obj, last_step=latest_step)
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


async def _task_list_responses(
    tasks: list[Task], organization_id: str, principal: RequestPrincipal | None
) -> list[TaskResponse]:
    if not await app.AGENT_FUNCTION.should_check_browser_session_artifacts(principal, organization_id):
        return await asyncio.to_thread(lambda: [task.to_task_response() for task in tasks])
    responses: list[TaskResponse] = []
    with browser_session_artifact_read(principal):
        for offset in range(0, len(tasks), 8):
            responses.extend(
                await asyncio.gather(*(app.agent.build_task_response(task) for task in tasks[offset : offset + 8]))
            )
    return responses


async def _task_list_response(tasks: list[Task], organization_id: str) -> Response:
    with cache_child_run_artifact_access({}):
        responses = await _task_list_responses(tasks, organization_id, get_request_principal())
    return await asyncio.to_thread(lambda: CompactJSONResponse([response.model_dump() for response in responses]))


@legacy_base_router.get(
    "/tasks",
    tags=["agent"],
    response_model=list[Task],
    openapi_extra={
        "x-fern-sdk-method-name": "get_tasks",
    },
)
@legacy_base_router.get(
    "/tasks/",
    response_model=list[Task],
    include_in_schema=False,
)
async def get_tasks(
    filters: Annotated[TaskListFilters, Depends(task_list_filters)],
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    cursor: str | None = Query(None, max_length=_TASK_CURSOR_MAX_LENGTH),
) -> Response:
    """
    Get all tasks.
    :param cursor: Opt-in keyset pagination. Pass an empty cursor to start, then the X-Next-Cursor response header
        to continue; the header is absent on the last page. Rows are ordered by (sort, task_id) and page must stay 1.
        A cursor only works with the organization, sort, order and filters it was issued for. Each page is a fresh
        query, so a walk is not a snapshot: with sort=modified_at or a task_status filter, a task that changes during
        the walk can be skipped or returned twice.
    :param page: Starting page, defaults to 1
    :param page_size: Page size, defaults to 10
    :param task_status: Task status filter
    :param workflow_run_id: Workflow run id filter
    :param only_standalone_tasks: Only standalone tasks, tasks which are part of a workflow run will be filtered out
    :param order: Direction to sort by, ascending or descending
    :param sort: Column to sort by, created_at or modified_at
    :return: List of tasks with pagination without steps populated. Steps can be populated by calling the
        get_agent_task endpoint.
    """
    analytics.capture("skyvern-oss-agent-tasks-get")
    if cursor is None:
        tasks = await app.DATABASE.tasks.get_tasks(
            page, page_size, organization_id=current_org.organization_id, **asdict(filters)
        )
        await _redact_browser_session_addresses(tasks, current_org.organization_id)
        return await _task_list_response(tasks, current_org.organization_id)

    if page != 1:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="page cannot be combined with cursor",
        )
    scope = _task_cursor_scope(current_org.organization_id, filters)
    tasks = await app.DATABASE.tasks.get_tasks(
        page_size=page_size + 1,
        organization_id=current_org.organization_id,
        keyset=True,
        after=_decode_task_cursor(cursor, scope),
        **asdict(filters),
    )
    page_tasks = tasks[:page_size]
    await _redact_browser_session_addresses(page_tasks, current_org.organization_id)
    response = await _task_list_response(page_tasks, current_org.organization_id)
    if len(tasks) > page_size:
        response.headers[TASK_NEXT_CURSOR_HEADER] = _encode_task_cursor(scope, page_tasks[-1], filters.order_by_column)
    return response


_RUN_IDENTIFIER_SEARCH_DESCRIPTION = (
    "A complete browser profile ID, browser session ID or credential ID matches the run that used it "
    "exactly (no substring match). A complete workflow run ID matches that run. A complete task ID "
    "matches the workflow run the task ran in, when this list includes that run, or the standalone task "
    "itself where standalone tasks are listed. A complete browser profile, browser session, workflow run "
    "or task ID is matched against those identifiers only, not the text fields. A credential ID matches "
    "when it is the run's "
    "sequential credential, the credential the run selected from a pool or fell back to, or the "
    "credential bound by a credential parameter on the run's workflow version when the run was created "
    "and the run recorded no selection for it."
)
_RUN_SEARCH_KEY_DESCRIPTION = (
    "Case-insensitive substring search across: workflow run ID, "
    "parameter key, parameter description, run parameter value, "
    "extra HTTP headers and webhook callback URL. A run is returned if any of these fields match. "
    "Soft-deleted parameter definitions are excluded from key/description matching. "
    + _RUN_IDENTIFIER_SEARCH_DESCRIPTION
)
_WORKFLOW_RUN_SEARCH_KEY_DESCRIPTION = (
    _RUN_SEARCH_KEY_DESCRIPTION + " The workflow title and workflow permanent ID are matched as well."
)
_RUN_SEARCH_KEY_EXAMPLES = ["login_url", "wr_abc123", "bp_123456789", "cred_123456789"]


async def _redact_workflow_run_list(runs: list[WorkflowRun], organization_id: str) -> list[WorkflowRun]:
    with browser_session_artifact_read(get_request_principal()):
        return await redact_workflow_run_artifact_rows(runs, organization_id)


class _RunListFailureReason(BaseModel):
    workflow_run_id: str
    failure_reason: str | None


async def _redact_run_list_reasons(items: list[TaskRunListItem], organization_id: str) -> None:
    items_with_reasons = [item for item in items if item.failure_reason]
    if not items_with_reasons:
        return
    reasons = [
        _RunListFailureReason(workflow_run_id=item.run_id, failure_reason=item.failure_reason)
        for item in items_with_reasons
    ]
    with browser_session_artifact_read(get_request_principal()):
        redacted = await redact_workflow_run_artifact_rows(reasons, organization_id)
    for item, row in zip(items_with_reasons, redacted, strict=True):
        item.failure_reason = row.failure_reason


# What a caller without run read access sees in a list of WorkflowRun rows: status and metadata. Any other field,
# including one added later, is reset to its default, so run inputs, settings and failure text stay with run readers.
WORKFLOW_RUN_LIST_METADATA_FIELDS = frozenset(
    {
        "workflow_run_id",
        "workflow_id",
        "workflow_permanent_id",
        "organization_id",
        "workflow_title",
        "browser_session_id",
        "browser_profile_id",
        "browser_sink_profile_id",
        "debug_session_id",
        "status",
        "attempt",
        "retry_pending",
        "next_attempt_at",
        "attempts",
        "retried_from_workflow_run_id",
        "fallback_attempt",
        "parent_workflow_run_id",
        "run_with",
        "script_run",
        "job_id",
        "depends_on_workflow_run_id",
        "trigger_type",
        "workflow_schedule_id",
        "copilot_session_id",
        "created_by",
        "credits_used",
        "cached_credits_used",
        "queued_at",
        "started_at",
        "finished_at",
        "created_at",
        "modified_at",
    }
)
WORKFLOW_RUN_ATTEMPT_LIST_METADATA_FIELDS = frozenset(
    {
        "attempt_number",
        "status",
        "error_codes",
        "started_at",
        "finished_at",
        "retry_decision",
        "next_attempt_at",
        "webhook_sent_at",
    }
)


def _reset_fields_outside(model: BaseModel, kept: frozenset[str]) -> dict[str, Any]:
    return {
        name: field.get_default(call_default_factory=True)
        for name, field in type(model).model_fields.items()
        if name not in kept
    }


async def _project_run_list_for_role(runs: list[WorkflowRun]) -> list[WorkflowRun]:
    if await app.AGENT_FUNCTION.role_allows(get_request_principal(), "workflow_run.read"):
        return runs
    return [
        run.model_copy(
            update={
                **_reset_fields_outside(run, WORKFLOW_RUN_LIST_METADATA_FIELDS),
                # The reset drops the marker the status serializer projects from, so carry the projected status.
                "status": workflow_run_status_for_reads(
                    status=run.status, otp_request_id=run.otp_request_id, started_at=run.started_at
                ),
                "attempts": [
                    attempt.model_copy(update=_reset_fields_outside(attempt, WORKFLOW_RUN_ATTEMPT_LIST_METADATA_FIELDS))
                    for attempt in run.attempts
                ],
            }
        )
        for run in runs
    ]


@legacy_base_router.get(
    "/runs",
    tags=["agent"],
    response_model=list[WorkflowRun | Task],
    openapi_extra={
        "x-fern-sdk-method-name": "get_runs",
    },
)
@legacy_base_router.get(
    "/runs/",
    response_model=list[WorkflowRun | Task],
    include_in_schema=False,
)
async def get_runs(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE),
    status: Annotated[list[WorkflowRunStatus] | None, Query()] = None,
    search_key: str | None = Query(
        None,
        description=_RUN_SEARCH_KEY_DESCRIPTION,
        examples=_RUN_SEARCH_KEY_EXAMPLES,
    ),
) -> Response:
    analytics.capture("skyvern-oss-agent-runs-get")

    # temporary limit to 100 runs
    if page > 10:
        return []

    async with _run_input_search_scope(search_key):
        runs = await app.DATABASE.workflow_runs.get_all_runs(
            current_org.organization_id,
            page=page,
            page_size=page_size,
            status=status,
            search_key=search_key,
            project_status_for_reads=True,
        )
    await app.WORKFLOW_SERVICE._attach_latest_attempt_views([run for run in runs if isinstance(run, WorkflowRun)])
    workflow_runs = iter(
        await _project_run_list_for_role(
            await _redact_workflow_run_list(
                [run for run in runs if isinstance(run, WorkflowRun)], current_org.organization_id
            )
        )
    )
    tasks = [run for run in runs if isinstance(run, Task)]
    if tasks:
        with cache_child_run_artifact_access({}):
            task_responses = await _task_list_responses(tasks, current_org.organization_id, get_request_principal())
    else:
        task_responses = []
    task_rows = iter(task_responses)
    redacted_runs: list[WorkflowRun | Task] = []
    for run in runs:
        if isinstance(run, WorkflowRun):
            redacted_runs.append(next(workflow_runs))
        else:
            task = next(task_rows).request
            if not isinstance(task, Task):
                raise RuntimeError("Task list response did not retain the task")
            redacted_runs.append(task)
    runs = redacted_runs
    await _redact_browser_session_addresses(runs, current_org.organization_id)
    # status and failure_category take their public JSON-mode forms, as response_model serialization would give them;
    # every other field keeps this route's existing encoding.
    return await asyncio.to_thread(
        lambda: CompactJSONResponse(
            [run.model_dump() | run.model_dump(mode="json", include={"failure_category", "status"}) for run in runs]
        )
    )


_MAX_TAG_FILTER_TERMS = 20


def _parse_tag_filter_terms(tags: list[str] | None) -> list[tuple[str | None, str | None]]:
    """Parse a repeated/comma-separated ``tags`` query param into (key, value) filter terms.

    Shared by ``get_runs_v2``, ``get_workflow_runs_by_id``, and ``get_workflows``. Each term is a
    label (``production`` -> ``(None, "production")``), a group wildcard (``env:*`` -> ``("env", None)``),
    or an exact group:label (``env:prod`` -> ``("env", "prod")``); malformed terms raise a 400.

    Terms are deduplicated, then capped at ``_MAX_TAG_FILTER_TERMS`` (400 beyond it): the
    ``Query(max_length=20)`` on callers only bounds repeated params, not the comma-split
    expansion, and each distinct term becomes its own AND'd subquery.
    """
    # A lone empty value (?tags= with nothing else) is a no-op for backward
    # compat; any blank segment alongside real ones — comma (env:prod,) or
    # repeated (tags=env:prod&tags=) — is malformed, so both encodings 400 alike.
    tag_groups = tags or []
    if tag_groups == [""]:
        tag_groups = []
    # Split on the FIRST colon: no colon -> value-only (None, value); value `*` ->
    # group-only (key, None); else exact (key, value), whose value may contain colons.
    invalid_term_detail = "expected 'label', 'key:*', or 'key:value'"
    parsed_tags: list[tuple[str | None, str | None]] = []
    for raw_group in tag_groups:
        for raw_term in raw_group.split(","):
            term = raw_term.strip()
            if not term:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail="Invalid tag filter; empty term.",
                )
            tag_key, sep, tag_value = term.partition(":")
            if not sep:
                parsed_tags.append((None, term))
                continue
            tag_key, tag_value = tag_key.strip(), tag_value.strip()
            if not tag_key:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid tag filter '{term}'; {invalid_term_detail}.",
                )
            if tag_value == "*":
                parsed_tags.append((tag_key, None))
            elif not tag_value:
                raise HTTPException(
                    status_code=http_status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid tag filter '{term}'; {invalid_term_detail}.",
                )
            else:
                parsed_tags.append((tag_key, tag_value))
    deduped_tags = list(dict.fromkeys(parsed_tags))
    if len(deduped_tags) > _MAX_TAG_FILTER_TERMS:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"Too many tag filter terms; at most {_MAX_TAG_FILTER_TERMS} distinct terms are allowed.",
        )
    return deduped_tags


async def _parse_and_gate_tag_filter_terms(
    tags: list[str] | None,
    current_org: Organization,
) -> list[tuple[str | None, str | None]]:
    parsed_tags = _parse_tag_filter_terms(tags)
    if parsed_tags:
        await require_workflow_tagging(current_org)
    return parsed_tags


_RUNS_LIST_TIMEOUT_RETRY_AFTER_SECONDS = 15
_RUNS_LIST_SEARCH_TIMEOUT_DETAIL = (
    "Free-text run search exceeded its time limit. Try an exact browser profile or session ID, or a complete run ID."
)
_WORKFLOW_RUNS_SEARCH_MAX_RESULT_WINDOW_DETAIL = (
    f"Unindexed free-text workflow-run searches are limited to the first {MAX_SEARCH_FETCH_LIMIT:,} results. "
    "Split the search into narrower created_at windows or use a complete run/task ID."
)
_WORKFLOW_RUNS_SEARCH_TIMEOUT_DETAIL = (
    "Free-text run search exceeded its time limit. Retry with a created_at_start/created_at_end "
    "window of a few weeks or less, or search an exact browser profile or session ID, or a complete run ID."
)
_WORKFLOW_RUNS_FILTER_TIMEOUT_DETAIL = (
    "This run list filter exceeded its time limit. Retry with a created_at_start/created_at_end window of a few "
    "weeks or less."
)
# Unindexed free text walks the org's run history newest-first, so without a caller start it is bounded to
# the window before the caller's end (or now). A product guardrail, not a measured optimum.
_ORG_RUNS_SEARCH_DEFAULT_WINDOW = timedelta(days=30)
_ORG_RUNS_SEARCH_TIMEOUT_DETAIL = (
    "Free-text run search exceeded its time limit. Retry with a narrower created_at_start/created_at_end "
    "window (a search without created_at_start covers only the 30 days before created_at_end or now), or "
    "search an exact browser profile or session ID, or a complete run ID."
)
_ORG_RUNS_SEARCH_KEY_DESCRIPTION = (
    _WORKFLOW_RUN_SEARCH_KEY_DESCRIPTION + " Without created_at_start, a search other than a complete browser "
    "profile, browser session, workflow run or task ID covers only runs created in the 30 days before "
    "created_at_end (or before now)."
)
_ORG_RUNS_CREATED_AT_START_DESCRIPTION = (
    "Only include runs created at or after this timestamp (ISO 8601; a value without an offset is read as UTC). "
    "Supplying it replaces the 30-day default window of a free-text search_key."
)
_ORG_RUNS_CREATED_AT_END_DESCRIPTION = (
    "Only include runs created strictly before this timestamp (ISO 8601; a value without an offset is read as "
    "UTC). Without created_at_start, a free-text search_key covers the 30 days before this timestamp."
)


_LIST_TOTAL_COUNT_HEADER = "X-Total-Count"
_LIST_TOTAL_COUNT_CAPPED_HEADER = "X-Total-Count-Capped"


def _runs_list_filter_names(**filters: object | None) -> list[str]:
    """Names of the filters the request carried. Never the values: a search term, tag or agent id can
    be customer data, and the name alone identifies which query shape was slow."""
    return sorted(name for name, value in filters.items() if value)


def _runs_list_timeout_error(*, indexed_search: bool, search_detail: str) -> HTTPException:
    """The client-facing form of a runs-list search that ran out of time. An unindexed free-text
    search is the caller's to narrow; an exact browser, run or task identifier resolves through indexed equality
    lookups, so its timeout is transient and retryable."""
    if not indexed_search:
        # Do not suggest a rarer substring: the unindexed search can still walk the whole org.
        return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=search_detail)
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="This run list could not be computed in time. Please retry shortly.",
        headers={"Retry-After": str(_RUNS_LIST_TIMEOUT_RETRY_AFTER_SECONDS)},
    )


async def _add_list_total_headers(
    response: Response,
    list_total: Awaitable[ListTotal],
    *,
    list_name: str,
    organization_id: str,
    filters: list[str],
) -> None:
    """Report the list's capped total in headers; a failed count leaves them out and never fails the list."""
    deadline = asyncio.timeout(LIST_TOTAL_DEADLINE_SECONDS)
    try:
        async with deadline:
            total = await list_total
    except Exception as exc:
        LOG.warning(
            "list_total_count_failed",
            list_name=list_name,
            organization_id=organization_id,
            # Names, never values: a search term, tag or agent id can carry customer data.
            filters=filters,
            error_type=type(exc).__name__,
            statement_timeout=is_statement_timeout(exc),
            deadline_exceeded=deadline.expired(),
        )
        return
    response.headers[_LIST_TOTAL_COUNT_HEADER] = str(total.count)
    if total.capped:
        response.headers[_LIST_TOTAL_COUNT_CAPPED_HEADER] = "true"


# NOTE: v2 returns TaskRunListItem from the unified task_runs table,
# replacing the v1 response type (list[WorkflowRun | Task]) which
# merged two separate queries. The v1 endpoint is preserved for
# backwards compatibility until clients migrate.
@base_router.get(
    "/runs",
    tags=["agent"],
    response_model=list[TaskRunListItem],
    summary="List runs",
    description=(
        "List the organization's task and agent runs, newest first, filterable by status, run type, agent, "
        "a free-text search term, and failure category. Returns a paginated array of run summaries."
    ),
    openapi_extra={
        "x-hidden": True,
        "x-fern-sdk-method-name": "get_runs_v2",
    },
)
@base_router.get(
    "/runs/",
    response_model=list[TaskRunListItem],
    include_in_schema=False,
)
async def get_runs_v2(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    page: int = Query(1, ge=1, le=100),
    page_size: int = Query(10, ge=1, le=100),
    status: Annotated[list[RunStatus] | None, Query()] = None,
    search_key: str | None = Query(
        None,
        min_length=3,
        description=(
            "Case-insensitive substring search (min 3 chars for trigram index) across the run's title, "
            "URL, run ID, agent (workflow) ID and inputs, plus a workflow run's webhook callback URL. "
            + _RUN_IDENTIFIER_SEARCH_DESCRIPTION
            + " Browser profile and credential IDs apply to workflow runs; a browser session ID also "
            "matches a standalone task that used it."
        ),
        examples=_RUN_SEARCH_KEY_EXAMPLES,
    ),
    run_type: Annotated[list[RunType] | None, Query()] = None,
    workflow_permanent_id: Annotated[
        list[str] | None,
        Query(
            max_length=50,
            description="Filter to runs of these workflows (agents). Repeat the param to include multiple.",
        ),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Query(
            max_length=20,
            description=(
                "Filter by run tags. Each term is a label (`production`), a group (`env:*`), "
                "or a group:label (`env:prod`). Repeat the param or comma-separate "
                "(`?tags=env:prod,env:staging`). AND across distinct terms, OR within a group's "
                "labels (`?tags=customer:acme,env:prod,env:staging` -> customer=acme AND env in "
                "(prod, staging)). A label term matches the value across any/no group. "
                "Matches current tag values only."
            ),
            examples=["env:prod", "production", "env:*", "customer:acme,env:prod"],
        ),
    ] = None,
    failure_category: str | None = Query(
        None,
        max_length=100,
        description=(
            "Exact-match filter on a workflow run's top classifier failure category "
            "(`failure_category[0].category`). A run whose first entry is an anti-bot diagnostic or a model "
            "verdict has no top category and never matches. Only failed, terminated, and timed_out runs are "
            "eligible; canceled runs are never returned by this filter. Applies to "
            "`run_type=workflow_run` only — combined with a task run_type it matches nothing."
        ),
        examples=["ANTI_BOT_DETECTION", "AUTH_FAILURE"],
    ),
    exclude_ember_runs: Annotated[
        bool,
        Query(
            description="Leave out the test runs that Ember starts while it builds an agent. They are listed by default.",
        ),
    ] = False,
    include_total: Annotated[bool, Query(include_in_schema=False)] = False,
) -> Response:
    analytics.capture("skyvern-oss-agent-runs-v2-get")
    if (search_key or workflow_permanent_id) and (page - 1) * page_size >= MAX_SEARCH_FETCH_LIMIT:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"Search pagination is limited to the first {MAX_SEARCH_FETCH_LIMIT} matches. Use a narrower search.",
        )

    run_tags = await _parse_and_gate_tag_filter_terms(tags, current_org)

    try:
        async with _run_input_search_scope(search_key):
            rows = await app.DATABASE.workflow_runs.get_all_runs_v2(
                current_org.organization_id,
                page=page,
                page_size=page_size,
                status=[s.value for s in status] if status else None,
                search_key=search_key,
                run_type=[r.value for r in run_type] if run_type else None,
                workflow_permanent_ids=workflow_permanent_id,
                run_tags=run_tags or None,
                failure_category=failure_category,
                exclude_ember_runs=exclude_ember_runs,
            )
    except SQLAlchemyError as exc:
        if not is_statement_timeout(exc) or not search_key:
            raise
        indexed_search = is_indexed_runs_list_search_key(search_key)
        LOG.warning(
            "runs_list_statement_timeout",
            organization_id=current_org.organization_id,
            # Names, never values: a search term, tag or agent id can carry customer data.
            filters=_runs_list_filter_names(
                status=status,
                search_key=search_key,
                run_type=run_type,
                workflow_permanent_id=workflow_permanent_id,
                tags=tags,
                failure_category=failure_category,
                exclude_ember_runs=exclude_ember_runs,
            ),
            page=page,
            page_size=page_size,
            # Null for an indexed identifier search: it is not capped, so it ran under the
            # connection's own timeout rather than this budget.
            statement_timeout_seconds=None if indexed_search else RUNS_LIST_STATEMENT_TIMEOUT_SECONDS,
        )
        raise _runs_list_timeout_error(
            indexed_search=indexed_search,
            search_detail=_RUNS_LIST_SEARCH_TIMEOUT_DETAIL,
        ) from exc
    items = [TaskRunListItem.model_validate(row) for row in rows]
    await _redact_run_list_reasons(items, current_org.organization_id)
    workflow_run_ids = [row["run_id"] for row in rows if row["task_run_type"] == RunType.workflow_run.value]
    latest_attempts = await app.DATABASE.workflow_run_attempts.get_latest_attempt_summaries_for_runs(workflow_run_ids)
    response_items = []
    for row, item in zip(rows, items, strict=True):
        response_item = item.model_dump(mode="json")
        response_item.update({"attempt": 1, "retry_pending": False, "next_attempt_at": None})
        latest_attempt = latest_attempts.get(row["run_id"])
        if latest_attempt is not None:
            retry_pending = is_retry_pending(
                RunStatus(row["status"]),
                row["workflow_run_finished_at"],
                latest_attempt,
            )
            response_item.update(
                {
                    "attempt": latest_attempt.attempt_number,
                    "retry_pending": retry_pending,
                    "next_attempt_at": latest_attempt.next_attempt_at if retry_pending else None,
                }
            )
        response_items.append(response_item)
    response = await asyncio.to_thread(CompactJSONResponse, response_items)
    if include_total:

        async def _count_runs_v2() -> ListTotal:
            # The scope's role lookups run inside the guarded count, so their failure drops only the headers.
            async with _run_input_search_scope(search_key):
                return await app.DATABASE.workflow_runs.count_all_runs_v2(
                    current_org.organization_id,
                    status=[s.value for s in status] if status else None,
                    search_key=search_key,
                    run_type=[r.value for r in run_type] if run_type else None,
                    workflow_permanent_ids=workflow_permanent_id,
                    run_tags=run_tags or None,
                    failure_category=failure_category,
                    exclude_ember_runs=exclude_ember_runs,
                )

        await _add_list_total_headers(
            response,
            _count_runs_v2(),
            list_name="runs",
            organization_id=current_org.organization_id,
            filters=_runs_list_filter_names(
                status=status,
                search_key=search_key,
                run_type=run_type,
                workflow_permanent_id=workflow_permanent_id,
                tags=tags,
                failure_category=failure_category,
                exclude_ember_runs=exclude_ember_runs,
            ),
        )
    return response


async def _task_artifact_access(task_id: str, organization_id: str) -> tuple[BrowserSessionArtifactAccess, bool]:
    principal = get_request_principal()
    if not await app.AGENT_FUNCTION.should_check_browser_session_artifacts(principal, organization_id):
        return BrowserSessionArtifactAccess(True), False
    task = await app.DATABASE.tasks.get_task(task_id, organization_id=organization_id)
    if not task:
        return BrowserSessionArtifactAccess(False), False
    with browser_session_artifact_read(principal):
        access = await browser_session_artifact_access(
            organization_id,
            session_ids=[task.browser_session_id],
            workflow_run_id=task.workflow_run_id,
            runnable_ids=[task_id],
        )
        if task.workflow_run_id:
            child_access = await child_run_artifact_access(organization_id, task.workflow_run_id)
            if not child_access.allowed:
                return child_access, True
    return access, False


async def _redacted_input_values_for_actions(
    actions: Sequence[Action], task_id: str | None = None, organization_id: str | None = None
) -> frozenset[str]:
    workflow_run_id = next((action.workflow_run_id for action in actions if action.workflow_run_id), None)
    if workflow_run_id is None and task_id:
        # A step that failed before acting has no action to name the run.
        task = await app.DATABASE.tasks.get_task(task_id, organization_id=organization_id)
        workflow_run_id = task.workflow_run_id if task else None
    return await redacted_input_values_for_stored_run(workflow_run_id)


@legacy_base_router.get(
    "/tasks/{task_id}/steps",
    tags=["agent"],
    response_model=list[Step],
    openapi_extra={
        "x-fern-sdk-method-name": "get_steps",
    },
)
@legacy_base_router.get(
    "/tasks/{task_id}/steps/",
    response_model=list[Step],
    include_in_schema=False,
)
async def get_steps(
    task_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    """
    Get all steps for a task.
    :param task_id:
    :return: List of steps for a task with pagination.
    """
    analytics.capture("skyvern-oss-agent-task-steps-get")
    steps = await app.DATABASE.tasks.get_task_steps(task_id, organization_id=current_org.organization_id)
    actions = await app.DATABASE.tasks.get_task_actions_hydrated(task_id, organization_id=current_org.organization_id)
    marked_ids, values = one_time_code_markers(actions)
    redacted_inputs = await _redacted_input_values_for_actions(actions, task_id, current_org.organization_id)
    access, descendant_denied = await _task_artifact_access(task_id, current_org.organization_id)
    return await asyncio.to_thread(
        lambda: CompactJSONResponse(
            [
                (
                    redact_descendant_entity(step, preserve=STEP_METADATA)
                    if descendant_denied
                    else access.redact_output(
                        mask_redacted_inputs_in_step(
                            redact_one_time_code_step(step, marked_ids, values), redacted_inputs
                        )
                    )
                ).model_dump(exclude_none=True)
                for step in steps
            ]
        )
    )


@legacy_base_router.get(
    "/{entity_type}/{entity_id}/artifacts",
    tags=["agent"],
    response_model=list[Artifact],
    openapi_extra={
        "x-fern-sdk-method-name": "get_artifacts",
    },
)
@legacy_base_router.get(
    "/{entity_type}/{entity_id}/artifacts/",
    response_model=list[Artifact],
    include_in_schema=False,
)
async def get_artifacts(
    entity_type: EntityType,
    entity_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    """
    Get all artifacts for an entity (step, task, workflow_run).

    Args:
        entity_type: Type of entity to fetch artifacts for
        entity_id: ID of the entity
        current_org: Current organization from auth

    Returns:
        List of artifacts for the entity

    Raises:
        HTTPException: If entity is not supported
    """

    if entity_type not in entity_type_to_param:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid entity_type: {entity_type}",
        )

    analytics.capture("skyvern-oss-agent-entity-artifacts-get")
    params = {
        entity_type_to_param[entity_type]: entity_id,
    }
    artifacts = await app.DATABASE.artifacts.get_artifacts_by_entity_id(
        organization_id=current_org.organization_id,
        include_legacy_null_org=False,
        **params,  # type: ignore[arg-type]
    )
    await _authorize_artifact_list(artifacts)

    signed_urls = await app.ARTIFACT_MANAGER.get_share_links_with_bundle_support(artifacts)
    for i, artifact in enumerate(artifacts):
        artifact.signed_url = signed_urls[i]
    await app.ARTIFACT_MANAGER.mark_archived_artifacts(artifacts)

    return await asyncio.to_thread(lambda: CompactJSONResponse([artifact.model_dump() for artifact in artifacts]))


@legacy_base_router.get(
    "/tasks/{task_id}/steps/{step_id}/artifacts",
    tags=["agent"],
    response_model=list[Artifact],
    openapi_extra={
        "x-fern-sdk-method-name": "get_step_artifacts",
    },
)
@legacy_base_router.get(
    "/tasks/{task_id}/steps/{step_id}/artifacts/",
    response_model=list[Artifact],
    include_in_schema=False,
)
async def get_step_artifacts(
    task_id: str,
    step_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    """
    Get all artifacts for a list of steps.
    :param task_id:
    :param step_id:
    :return: List of artifacts for a list of steps.
    """
    analytics.capture("skyvern-oss-agent-task-step-artifacts-get")
    artifacts = await app.DATABASE.artifacts.get_artifacts_for_task_step(
        task_id,
        step_id,
        organization_id=current_org.organization_id,
    )
    await _authorize_artifact_list(artifacts)
    signed_urls = await app.ARTIFACT_MANAGER.get_share_links_with_bundle_support(artifacts)
    for i, artifact in enumerate(artifacts):
        artifact.signed_url = signed_urls[i]
    await app.ARTIFACT_MANAGER.mark_archived_artifacts(artifacts)
    return await asyncio.to_thread(lambda: CompactJSONResponse([artifact.model_dump() for artifact in artifacts]))


@legacy_base_router.get(
    "/tasks/{task_id}/actions",
    response_model=list[Action],
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_actions",
    },
)
@legacy_base_router.get(
    "/tasks/{task_id}/actions/",
    response_model=list[Action],
    include_in_schema=False,
)
async def get_actions(
    task_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> list[Action]:
    analytics.capture("skyvern-oss-agent-task-actions-get")
    # Hydrated, not the base read: the typed value of an INPUT_TEXT lives only in action_json, so
    # Action.model_validate on the ORM row returns text=None for every row.
    hydrated = await app.DATABASE.tasks.get_task_actions_hydrated(task_id, organization_id=current_org.organization_id)
    access, descendant_denied = await _task_artifact_access(task_id, current_org.organization_id)
    actions = mask_redacted_inputs_in_actions(
        redact_one_time_code_actions(hydrated), await _redacted_input_values_for_actions(hydrated)
    )
    if descendant_denied:
        actions = [
            redact_descendant_entity(Action.model_validate(action.model_dump()), preserve=ACTION_METADATA)
            for action in actions
        ]
    else:
        actions = access.redact_output(actions)
    if caps_run_response_values(x_user_agent):
        # Hydration puts a completion action's whole response/output on the wire, which the app
        # renders with JSON.stringify on the main thread. Same bound the run-detail reads apply.
        for action in actions:
            cap_action_payloads(action, task_id=task_id)
    return actions


@legacy_base_router.post(
    "/workflows/{workflow_id}/run",
    response_model=RunWorkflowResponse,
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "run_workflow_legacy",
    },
    responses={503: OPENAPI_SHED_RESPONSE},
)
@legacy_base_router.post(
    "/workflows/{workflow_id}/run/",
    response_model=RunWorkflowResponse,
    include_in_schema=False,
)
@legacy_base_router.post(
    "/otp-bound/workflows/{workflow_id}/run",
    response_model=RunWorkflowResponse,
    include_in_schema=False,
    dependencies=[OTP_BOUND_ROUTE],
)
@legacy_base_router.post(
    "/otp-bound/workflows/{workflow_id}/run/",
    response_model=RunWorkflowResponse,
    include_in_schema=False,
    dependencies=[OTP_BOUND_ROUTE],
)
async def run_workflow_legacy(
    request: Request,
    background_tasks: BackgroundTasks,
    workflow_id: str,  # this is the workflow_permanent_id internally
    workflow_request: WorkflowRequestBody,
    version: Annotated[int | None, Query(ge=1, le=MAX_INT4)] = None,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    template: bool = Query(False),
    x_api_key: Annotated[str | None, Header()] = None,
    x_max_steps_override: Annotated[int | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
) -> RunWorkflowResponse:
    _require_unambiguous_otp_admission(request, workflow_request.otp_request_id)
    _require_strict_local_browser_inputs(workflow_request, workflow_request.otp_request_id)
    if workflow_request.webhook_callback_url:
        workflow_request.webhook_callback_url = validate_webhook_url(
            workflow_request.webhook_callback_url, field_name="webhook_callback_url"
        )
    analytics.capture("skyvern-oss-agent-workflow-execute")
    current_org = caller.organization
    context = skyvern_context.ensure_context()
    request_id = context.request_id
    await PermissionCheckerFactory.get_instance().check(
        current_org,
        browser_session_id=workflow_request.browser_session_id,
    )
    await app.RATE_LIMITER.rate_limit_submit_run(current_org.organization_id)

    legacy_trigger_type = workflow_run_trigger_type_from_user_agent(x_user_agent)
    async with run_submission_slot(current_org.organization_id):
        try:
            workflow_run = await workflow_service.run_workflow(
                workflow_id=workflow_id,
                organization=current_org,
                workflow_request=workflow_request,
                template=template,
                version=version,
                max_steps=x_max_steps_override,
                api_key=x_api_key,
                request_id=request_id,
                request=request,
                background_tasks=background_tasks,
                trigger_type=legacy_trigger_type,
                tag_write_context=_tag_write_context_from_caller(caller),
                created_by=user_id,
                refuse_unusable_parameters_before_create=True,
            )
        except MissingBrowserAddressError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except OTPRequestAlreadyBoundError as e:
            raise HTTPException(status_code=409, detail="otp_request_id is already bound to another run") from e
    background_tasks.add_task(
        app.AGENT_FUNCTION.on_run_created,
        organization_id=current_org.organization_id,
        run_id=workflow_run.workflow_run_id,
        run_type=RunType.workflow_run,
        caller_type=caller.caller_type,
    )

    return RunWorkflowResponse(
        workflow_id=workflow_id,
        workflow_run_id=workflow_run.workflow_run_id,
    )


@base_router.get(
    "/workflows/runs",
    response_model=list[WorkflowRun],
    tags=["Runs"],
    description=(
        "List workflow runs across all workflows for the current organization.\n\n"
        "Results are paginated and can be filtered by **status**, **search_key**, and **error_code**. "
        "All filters are combined with **AND** logic — a run must match every supplied filter to be returned.\n\n"
        "### search_key\n\n"
        "A case-insensitive substring search that matches against **any** of the following fields:\n\n"
        "| Searched field | Description |\n"
        "|---|---|\n"
        "| `workflow_run_id` | The unique run identifier (e.g. `wr_123…`) |\n"
        "| `workflow_permanent_id` | The permanent ID of the workflow that ran (e.g. `wpid_123…`) |\n"
        "| Workflow **title** | The title of the workflow that ran |\n"
        "| Parameter **key** | The `key` of any workflow parameter definition associated with the run |\n"
        "| Parameter **description** | The `description` of any workflow parameter definition |\n"
        "| Run parameter **value** | The actual value supplied for any parameter when the run was created |\n"
        "| `extra_http_headers` | Extra HTTP headers attached to the run (header names, and values that are a bare `{{ parameter }}` reference) |\n"
        "| `webhook_callback_url` | The webhook URL the run posts its result to |\n\n"
        "Soft-deleted parameter definitions are excluded from key/description matching. "
        "A run is returned if **any** of the fields above contain the search term.\n\n"
        "A **complete** identifier also matches the run that used it, by exact equality:\n\n"
        "| Identifier | Description |\n"
        "|---|---|\n"
        "| `browser_profile_id` | The browser profile the run used (e.g. `bp_123…`) |\n"
        "| `browser_session_id` | The browser session the run used (e.g. `pbs_123…`) |\n"
        "| **Credential id** | A credential the run used (e.g. `cred_123…`) |\n"
        "| `workflow_run_id` | The run itself (e.g. `wr_123…`) |\n"
        "| **Task id** | The workflow run the task ran in, when that run is top-level (e.g. `tsk_123…`) |\n\n"
        "A complete browser profile, browser session, workflow run or task id is matched against those "
        "identifiers only, not the text fields above. "
        "A credential id matches a run when it is the run's sequential credential, the credential the run "
        "selected from a pool or fell back to, or the credential bound by a credential parameter on the "
        "run's workflow version when the run was created and the run recorded no selection for that "
        "parameter. Other pool and fallback members the run did not use do not match.\n\n"
        "### Default search window\n\n"
        "A `search_key` other than a complete browser profile, browser session, workflow run or task id is matched "
        "only against runs created in the **30 days before `created_at_end`** (or before now) unless the request "
        "supplies `created_at_start`. This includes complete credential ids. Supply `created_at_start` (and "
        "optionally `created_at_end`) to search a different range. Explicit bounds apply to every search, complete "
        "ids included. Listings without `search_key` are not windowed. To fetch one run by its id, use "
        "`GET /v1/runs/{run_id}`.\n\n"
        "### created_at_start / created_at_end\n\n"
        "Optional ISO 8601 bounds on the run's creation time: `created_at_start` is inclusive and "
        "`created_at_end` is exclusive. A timestamp without an offset is read as UTC.\n\n"
        "### error_code\n\n"
        "An **exact-match** filter against the `error_code` field inside each task's `errors` JSON array. "
        "A run matches if **any** of its tasks contains an error object with a matching `error_code` value. "
        "Error codes are user-defined strings set during workflow execution "
        "(e.g. `INVALID_CREDENTIALS`, `LOGIN_FAILED`, `CAPTCHA_DETECTED`).\n\n"
        "### Combining filters\n\n"
        "All query parameters use AND logic:\n"
        "- `?status=failed` — only failed runs\n"
        "- `?status=failed&error_code=LOGIN_FAILED` — failed runs **and** have a LOGIN_FAILED error\n"
        "- `?status=failed&error_code=LOGIN_FAILED&search_key=prod_credential` — all three conditions must match "
        "(searched over the last 30 days)\n"
        "- `?search_key=prod_credential&created_at_start=2026-01-01T00:00:00Z&created_at_end=2026-02-01T00:00:00Z` "
        "— search one explicit month"
    ),
    summary="Get all runs",
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_runs",
    },
)
@base_router.get(
    "/workflows/runs/",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
@legacy_base_router.get(
    "/workflows/runs",
    response_model=list[WorkflowRun],
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_runs",
    },
)
@legacy_base_router.get(
    "/workflows/runs/",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
async def get_workflow_runs(
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number for pagination."),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE, description="Number of runs to return per page."),
    status: Annotated[list[WorkflowRunStatus] | None, Query(description="Filter by one or more run statuses.")] = None,
    search_key: str | None = Query(
        None,
        max_length=500,
        description=_ORG_RUNS_SEARCH_KEY_DESCRIPTION,
        examples=_RUN_SEARCH_KEY_EXAMPLES,
    ),
    error_code: str | None = Query(
        None,
        max_length=500,
        description=(
            "Exact-match filter on the error_code field inside each task's errors JSON array. "
            "A run matches if any of its tasks contains an error with a matching error_code. "
            "Error codes are user-defined strings set during workflow execution."
        ),
        examples=["INVALID_CREDENTIALS", "LOGIN_FAILED", "CAPTCHA_DETECTED"],
    ),
    created_at_start: Annotated[
        datetime | None,
        Query(description=_ORG_RUNS_CREATED_AT_START_DESCRIPTION, examples=["2026-01-01T00:00:00Z"]),
    ] = None,
    created_at_end: Annotated[
        datetime | None,
        Query(description=_ORG_RUNS_CREATED_AT_END_DESCRIPTION, examples=["2026-02-01T00:00:00Z"]),
    ] = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[WorkflowRun]:
    """
    List workflow runs across all workflows for the current organization.

    All filters (**status**, **search_key**, **error_code**) are combined with AND logic.

    **search_key** performs a case-insensitive substring match across:
    - `workflow_run_id` — the unique run identifier
    - `workflow_permanent_id` and the workflow **title**
    - Parameter **key** and **description** from workflow parameter definitions (soft-deleted parameters excluded)
    - Run parameter **value** — the actual value supplied when the run was created
    - `extra_http_headers` — header names, and values that are a bare `{{ parameter }}` reference
    - `webhook_callback_url` — the webhook URL the run posts its result to

    A **complete** `browser_profile_id`, `browser_session_id` or credential ID matches the run that used
    it by exact equality, a complete `workflow_run_id` matches that run, and a complete task ID matches the
    top-level workflow run the task ran in. A complete browser profile, browser session, workflow run or
    task ID is matched against those identifiers only, not the text fields above. A credential ID matches
    when it is the run's sequential credential, the credential the run selected from a pool or fell back
    to, or the credential bound by a credential parameter on the run's workflow version when the run was
    created and the run recorded no selection for that parameter.

    A `search_key` other than a complete browser profile, browser session, workflow run or task ID
    (credential IDs included) searches only runs created in the 30 days before `created_at_end` (or before
    now) unless `created_at_start` is supplied. Explicit bounds apply to every search, complete IDs included.
    Listings without `search_key` are not windowed.

    **created_at_start** (inclusive) and **created_at_end** (exclusive) bound the run's creation time;
    a timestamp without an offset is read as UTC.

    **error_code** performs an exact match against the `error_code` field in the `errors`
    JSON array on each task. A run matches if *any* of its tasks has a matching error code.

    **Examples:**
    - All failed runs: `?status=failed`
    - Failed runs with a specific error: `?status=failed&error_code=INVALID_CREDENTIALS`
    - Runs from the last 30 days matching a parameter value: `?search_key=https://example.com`
    - Runs from the last 30 days matching part of a run ID: `?search_key=wr_abc123`
    - The run with a complete run ID, at any age: `?search_key=wr_123456789012345678`
    - Runs from the last 30 days that used a credential: `?search_key=cred_123456789`
    - An older range: `?search_key=my_credential&created_at_start=2026-01-01T00:00:00Z`
    - Combined: `?status=failed&error_code=LOGIN_FAILED&search_key=my_credential`
    """
    analytics.capture("skyvern-oss-agent-workflow-runs-get")
    default_window_applied = (
        bool(search_key and not is_indexed_runs_list_search_key(search_key)) and created_at_start is None
    )
    effective_created_at_start = created_at_start
    if default_window_applied:
        window_end = to_naive_utc(created_at_end) or naive_utc_now()
        # Floor instead of subtracting past datetime.min, which would raise OverflowError and surface as a 500.
        effective_created_at_start = max(window_end, datetime.min + _ORG_RUNS_SEARCH_DEFAULT_WINDOW) - (
            _ORG_RUNS_SEARCH_DEFAULT_WINDOW
        )
    try:
        async with _run_input_search_scope(search_key):
            workflow_runs = await app.WORKFLOW_SERVICE.get_workflow_runs(
                organization_id=current_org.organization_id,
                page=page,
                page_size=page_size,
                status=status,
                search_key=search_key,
                error_code=error_code,
                created_at_start=effective_created_at_start,
                created_at_end=created_at_end,
                project_status_for_reads=True,
            )
        workflow_runs = await _redact_workflow_run_list(workflow_runs, current_org.organization_id)
        await _redact_browser_session_addresses(workflow_runs, current_org.organization_id)
        return await _project_run_list_for_role(workflow_runs)
    except RunsListSearchCanceled as exc:
        LOG.warning(
            "runs_list_statement_timeout",
            organization_id=current_org.organization_id,
            # Names, never values: a search term can carry customer data.
            filters=_runs_list_filter_names(
                status=status,
                search_key=search_key,
                error_code=error_code,
                created_at_start=created_at_start,
                created_at_end=created_at_end,
            ),
            default_window_applied=default_window_applied,
            page=page,
            page_size=page_size,
            statement_timeout_seconds=exc.statement_timeout_seconds,
        )
        raise _runs_list_timeout_error(
            indexed_search=exc.indexed_search,
            search_detail=_ORG_RUNS_SEARCH_TIMEOUT_DETAIL,
        ) from exc


_WORKFLOW_RUNS_BY_ID_DESCRIPTION = (
    "List runs for a specific workflow.\n\n"
    "Supports filtering by **status**, **search_key**, and **error_code**. "
    "All filters are combined with **AND** logic.\n\n"
    f"Unindexed free-text searches can paginate only through the first {MAX_SEARCH_FETCH_LIMIT:,} matching runs. "
    "Split larger exports into narrower `created_at_start`/`created_at_end` windows or use a complete run/task ID.\n\n"
    "### search_key\n\n" + _WORKFLOW_RUN_SEARCH_KEY_DESCRIPTION + "\n\n"
    "### error_code\n\n"
    "Exact-match filter on the `error_code` field inside each task's `errors` JSON array. "
    "A run matches if any of its tasks contains an error with a matching `error_code`."
)

_PUBLIC_WORKFLOW_RUNS_BY_ID_DESCRIPTION = (
    _WORKFLOW_RUNS_BY_ID_DESCRIPTION + "\n\n"
    "### include_child_runs\n\n"
    "Child runs — runs this workflow started from inside another workflow run — are **excluded by "
    "default**, so the history shows only top-level runs. Pass `include_child_runs=true` to list them "
    "as well; every run carries a `parent_workflow_run_id` that is `null` for top-level runs."
)


@asynccontextmanager
async def _run_input_search_scope(search_key: str | None) -> AsyncIterator[None]:
    if not search_key:
        yield
        return
    principal = get_request_principal()
    access = RunInputSearchAccess(
        run_inputs=await app.AGENT_FUNCTION.role_allows(principal, "workflow_run.read"),
        agent_definition=await app.AGENT_FUNCTION.role_allows(principal, "workflow.read"),
    )
    token = RUN_INPUT_SEARCH_ACCESS.set(access)
    try:
        yield
    finally:
        RUN_INPUT_SEARCH_ACCESS.reset(token)


# Hidden while only the app's agent page uses them. failure_category matches each run's primary (first) category;
# a duration bound leaves out runs that have not finished.
_RunFailureCategoryFilter = Annotated[
    list[Annotated[str, StringConstraints(min_length=1, max_length=100)]] | None,
    Query(include_in_schema=False, max_length=20),
]
_RunDurationMsFilter = Annotated[int | None, Query(ge=0, le=2_147_483_647, include_in_schema=False)]
_RunTriggerTypeFilter = Annotated[list[WorkflowRunTriggerType] | None, Query(include_in_schema=False, max_length=20)]


async def _get_workflow_runs_by_id(
    *,
    workflow_id: str,
    organization_id: str,
    page: int,
    page_size: int,
    status: list[WorkflowRunStatus] | None,
    search_key: str | None,
    error_code: str | None,
    exclude_child_runs: bool,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
    run_tags: Sequence[tuple[str | None, str | None]] | None = None,
    include_ember_runs: bool = False,
    workflow_run_ids: Sequence[str] | None = None,
    failure_categories: Sequence[str] | None = None,
    min_duration_ms: int | None = None,
    max_duration_ms: int | None = None,
    trigger_types: Sequence[WorkflowRunTriggerType] | None = None,
    list_total_response: Response | None = None,
) -> list[WorkflowRun]:
    analytics.capture("skyvern-oss-agent-workflow-runs-get")
    if min_duration_ms is not None and max_duration_ms is not None and min_duration_ms > max_duration_ms:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="min_duration_ms must not be greater than max_duration_ms.",
        )
    # The role projection hides failure_category from roles without run read access; filtering by it would reveal it.
    if failure_categories and not await app.AGENT_FUNCTION.role_allows(get_request_principal(), "workflow_run.read"):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Your role can't filter runs by failure_category.",
        )
    trigger_type_values = [trigger_type.value for trigger_type in trigger_types] if trigger_types else None
    if (
        search_key
        and not is_indexed_runs_list_search_key(search_key)
        # Check the page end, not just its offset, so a large page_size cannot bypass the cap.
        and (page - 1) * page_size + page_size > MAX_SEARCH_FETCH_LIMIT
    ):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=_WORKFLOW_RUNS_SEARCH_MAX_RESULT_WINDOW_DETAIL,
        )

    try:
        async with _run_input_search_scope(search_key):
            workflow_runs = await app.WORKFLOW_SERVICE.get_workflow_runs_for_workflow_permanent_id(
                workflow_permanent_id=workflow_id,
                organization_id=organization_id,
                page=page,
                page_size=page_size,
                status=status,
                search_key=search_key,
                error_code=error_code,
                exclude_child_runs=exclude_child_runs,
                created_at_start=created_at_start,
                created_at_end=created_at_end,
                run_tags=run_tags,
                project_status_for_reads=True,
                include_ember_runs=include_ember_runs,
                workflow_run_ids=workflow_run_ids,
                failure_categories=failure_categories,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                trigger_types=trigger_type_values,
            )
            if list_total_response is not None:
                await _add_list_total_headers(
                    list_total_response,
                    app.DATABASE.workflow_runs.count_workflow_runs_for_workflow_permanent_id(
                        workflow_permanent_id=workflow_id,
                        organization_id=organization_id,
                        status=status,
                        search_key=search_key,
                        error_code=error_code,
                        exclude_child_runs=exclude_child_runs,
                        created_at_start=created_at_start,
                        created_at_end=created_at_end,
                        run_tags=run_tags,
                        project_status_for_reads=True,
                        include_ember_runs=include_ember_runs,
                        workflow_run_ids=workflow_run_ids,
                        failure_categories=failure_categories,
                        min_duration_ms=min_duration_ms,
                        max_duration_ms=max_duration_ms,
                        trigger_types=trigger_type_values,
                    ),
                    list_name="workflow_runs",
                    organization_id=organization_id,
                    filters=_runs_list_filter_names(
                        status=status,
                        search_key=search_key,
                        error_code=error_code,
                        created_at_start=created_at_start,
                        created_at_end=created_at_end,
                        tags=run_tags,
                        exclude_child_runs=exclude_child_runs,
                        include_ember_runs=include_ember_runs,
                        workflow_run_ids=workflow_run_ids,
                        failure_category=failure_categories,
                        min_duration_ms=min_duration_ms is not None,
                        max_duration_ms=max_duration_ms is not None,
                        trigger_type=trigger_types,
                    ),
                )
        workflow_runs = await _redact_workflow_run_list(workflow_runs, organization_id)
        await _redact_browser_session_addresses(workflow_runs, organization_id)
        return await _project_run_list_for_role(workflow_runs)
    except RunsListSearchCanceled as exc:
        # Only the search statement raises this, so a cancellation in the attempt lookup that
        # follows it stays a server error instead of being reported as a slow search.
        LOG.warning(
            "runs_list_statement_timeout",
            organization_id=organization_id,
            workflow_permanent_id=workflow_id,
            # Names, never values: a search term or tag can carry customer data.
            filters=_runs_list_filter_names(
                status=status,
                search_key=search_key,
                error_code=error_code,
                created_at_start=created_at_start,
                created_at_end=created_at_end,
                tags=run_tags,
                exclude_child_runs=exclude_child_runs,
                workflow_run_ids=workflow_run_ids,
                failure_category=failure_categories,
                min_duration_ms=min_duration_ms is not None,
                max_duration_ms=max_duration_ms is not None,
                trigger_type=trigger_types,
            ),
            page=page,
            page_size=page_size,
            statement_timeout_seconds=exc.statement_timeout_seconds,
        )
        filtered_read = (
            bool(failure_categories)
            or min_duration_ms is not None
            or max_duration_ms is not None
            or bool(trigger_types)
        )
        raise _runs_list_timeout_error(
            indexed_search=exc.indexed_search,
            search_detail=_WORKFLOW_RUNS_FILTER_TIMEOUT_DETAIL
            if filtered_read or not search_key
            else _WORKFLOW_RUNS_SEARCH_TIMEOUT_DETAIL,
        ) from exc


@base_router.get(
    "/workflows/{workflow_id}/runs",
    response_model=list[WorkflowRun],
    tags=["Runs"],
    description=_PUBLIC_WORKFLOW_RUNS_BY_ID_DESCRIPTION,
    summary="Get all runs by agent",
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_runs_by_id",
    },
)
@base_router.get(
    "/workflows/{workflow_id}/runs/",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
async def get_workflow_runs_by_id(
    response: Response,
    workflow_id: str,
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number for pagination."),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE, description="Number of runs to return per page."),
    status: Annotated[list[WorkflowRunStatus] | None, Query(description="Filter by one or more run statuses.")] = None,
    search_key: str | None = Query(
        None,
        max_length=500,
        description=_WORKFLOW_RUN_SEARCH_KEY_DESCRIPTION,
        examples=_RUN_SEARCH_KEY_EXAMPLES,
    ),
    error_code: str | None = Query(
        None,
        max_length=500,
        description=(
            "Exact-match filter on the error_code field inside each task's errors JSON array. "
            "A run matches if any of its tasks contains an error with a matching error_code. "
            "Error codes are user-defined strings set during workflow execution."
        ),
        examples=["INVALID_CREDENTIALS", "LOGIN_FAILED", "CAPTCHA_DETECTED"],
    ),
    created_at_start: Annotated[
        datetime | None,
        Query(description="Only include runs created at or after this UTC timestamp (ISO 8601)."),
    ] = None,
    created_at_end: Annotated[
        datetime | None,
        Query(description="Only include runs created strictly before this UTC timestamp (ISO 8601)."),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Query(
            max_length=20,
            description=(
                "Filter by run tags. Each term is a label (`production`), a group (`env:*`), "
                "or a group:label (`env:prod`). Repeat the param or comma-separate "
                "(`?tags=env:prod,env:staging`). AND across distinct terms, OR within a group's "
                "labels (`?tags=customer:acme,env:prod,env:staging` -> customer=acme AND env in "
                "(prod, staging)). A label term matches the value across any/no group. "
                "Matches current tag values only."
            ),
            examples=["env:prod", "production", "env:*", "customer:acme,env:prod"],
        ),
    ] = None,
    include_child_runs: Annotated[
        bool,
        Query(
            description=(
                "Include child workflow runs — runs started from inside another workflow run. "
                "Excluded by default so the history shows only top-level runs."
            ),
        ),
    ] = False,
    include_total: Annotated[bool, Query(include_in_schema=False)] = False,
    failure_category: _RunFailureCategoryFilter = None,
    min_duration_ms: _RunDurationMsFilter = None,
    max_duration_ms: _RunDurationMsFilter = None,
    trigger_type: _RunTriggerTypeFilter = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[WorkflowRun]:
    """
    List runs for a specific workflow permanent id.

    The public API excludes child workflow runs so workflow histories only show top-level runs;
    ``include_child_runs=true`` opts back into them.
    All filters (**status**, **search_key**, **error_code**, **tags**) are combined with AND logic.
    """
    run_tags = await _parse_and_gate_tag_filter_terms(tags, current_org)

    return await _get_workflow_runs_by_id(
        workflow_id=workflow_id,
        organization_id=current_org.organization_id,
        page=page,
        page_size=page_size,
        status=status,
        search_key=search_key,
        error_code=error_code,
        created_at_start=created_at_start,
        created_at_end=created_at_end,
        exclude_child_runs=not include_child_runs,
        run_tags=run_tags or None,
        failure_categories=failure_category,
        min_duration_ms=min_duration_ms,
        max_duration_ms=max_duration_ms,
        trigger_types=trigger_type,
        list_total_response=response if include_total else None,
    )


@legacy_base_router.get(
    "/workflows/{workflow_id}/runs",
    response_model=list[WorkflowRun],
    tags=["agent"],
    description=_WORKFLOW_RUNS_BY_ID_DESCRIPTION,
    summary="Get all runs by agent",
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_runs_by_id",
    },
)
@legacy_base_router.get(
    "/workflows/{workflow_id}/runs/",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
async def get_workflow_runs_by_id_legacy(
    response: Response,
    workflow_id: str,
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number for pagination."),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE, description="Number of runs to return per page."),
    status: Annotated[list[WorkflowRunStatus] | None, Query(description="Filter by one or more run statuses.")] = None,
    search_key: str | None = Query(
        None,
        max_length=500,
        description=_WORKFLOW_RUN_SEARCH_KEY_DESCRIPTION,
        examples=_RUN_SEARCH_KEY_EXAMPLES,
    ),
    error_code: str | None = Query(
        None,
        max_length=500,
        description=(
            "Exact-match filter on the error_code field inside each task's errors JSON array. "
            "A run matches if any of its tasks contains an error with a matching error_code. "
            "Error codes are user-defined strings set during workflow execution."
        ),
        examples=["INVALID_CREDENTIALS", "LOGIN_FAILED", "CAPTCHA_DETECTED"],
    ),
    created_at_start: Annotated[
        datetime | None,
        Query(description="Only include runs created at or after this UTC timestamp (ISO 8601)."),
    ] = None,
    created_at_end: Annotated[
        datetime | None,
        Query(description="Only include runs created strictly before this UTC timestamp (ISO 8601)."),
    ] = None,
    tags: Annotated[
        list[str] | None,
        Query(
            max_length=20,
            description=(
                "Filter by run tags. Each term is a label (`production`), a group (`env:*`), "
                "or a group:label (`env:prod`). Repeat the param or comma-separate "
                "(`?tags=env:prod,env:staging`). AND across distinct terms, OR within a group's "
                "labels (`?tags=customer:acme,env:prod,env:staging` -> customer=acme AND env in "
                "(prod, staging)). A label term matches the value across any/no group. "
                "Matches current tag values only."
            ),
            examples=["env:prod", "production", "env:*", "customer:acme,env:prod"],
        ),
    ] = None,
    # The agent's Runs tab lists Ember's test runs; API callers keep the existing results.
    include_ember_runs: Annotated[bool, Query(include_in_schema=False)] = False,
    workflow_run_ids: Annotated[
        list[Annotated[str, StringConstraints(max_length=64)]] | None, Query(include_in_schema=False, max_length=100)
    ] = None,
    include_total: Annotated[bool, Query(include_in_schema=False)] = False,
    failure_category: _RunFailureCategoryFilter = None,
    min_duration_ms: _RunDurationMsFilter = None,
    max_duration_ms: _RunDurationMsFilter = None,
    trigger_type: _RunTriggerTypeFilter = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[WorkflowRun]:
    """
    List runs for a specific workflow permanent id using legacy endpoint behavior.

    Legacy callers keep seeing child workflow runs to avoid changing existing API behavior,
    including when a ``tags`` filter is active (child runs matching the filter stay visible).
    """
    run_tags = await _parse_and_gate_tag_filter_terms(tags, current_org)

    return await _get_workflow_runs_by_id(
        workflow_id=workflow_id,
        organization_id=current_org.organization_id,
        page=page,
        page_size=page_size,
        status=status,
        search_key=search_key,
        error_code=error_code,
        created_at_start=created_at_start,
        created_at_end=created_at_end,
        exclude_child_runs=False,
        run_tags=run_tags or None,
        include_ember_runs=include_ember_runs,
        workflow_run_ids=workflow_run_ids,
        failure_categories=failure_category,
        min_duration_ms=min_duration_ms,
        max_duration_ms=max_duration_ms,
        trigger_types=trigger_type,
        list_total_response=response if include_total else None,
    )


_WorkflowResponse = TypeVar("_WorkflowResponse", bound=WorkflowRunResponseBase)


def _copy_for_redaction(response: _WorkflowResponse) -> _WorkflowResponse:
    # The callers of one build share all other values, so redaction may only set fields of these two models.
    task_v2 = response.task_v2.model_copy() if response.task_v2 is not None else None
    return response.model_copy(update={"task_v2": task_v2})


@legacy_base_router.get(
    "/workflows/{workflow_id}/runs/{workflow_run_id}",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_run_with_workflow_id",
    },
)
@legacy_base_router.get(
    "/workflows/{workflow_id}/runs/{workflow_run_id}/",
    include_in_schema=False,
)
async def get_workflow_run_with_workflow_id(
    workflow_id: str,
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> dict[str, Any]:
    analytics.capture("skyvern-oss-agent-workflow-run-get")
    with (
        browser_session_artifact_read(get_request_principal()),
        capture_run_status_links(splits_large_outputs=True) as captured,
    ):
        response = await run_service.coalesce_in_flight(
            _build_workflow_run_with_workflow_id,
            current_org.organization_id,
            workflow_id,
            workflow_run_id,
            caps_run_response_values(x_user_agent),
        )
    response = _copy_for_redaction(response)
    await _redact_browser_session_addresses([response], current_org.organization_id)
    result = response.model_dump(by_alias=True)
    note_returned_run_status_links(response, captured)
    if captured.large_outputs is not None:
        return captured.large_outputs.response(result)  # type: ignore[return-value]
    return result


async def _build_workflow_run_with_workflow_id(
    organization_id: str, workflow_id: str, workflow_run_id: str, cap_output_values: bool
) -> WorkflowRunResponseBase:
    async with app.DATABASE.Session.reading():
        workflow_run_status_response = await app.WORKFLOW_SERVICE.build_workflow_run_status_response(
            workflow_permanent_id=workflow_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            include_cost=True,
            cap_output_values=cap_output_values,
        )
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session_by_runnable_id(
        runnable_id=workflow_run_id,
        organization_id=organization_id,
    )
    browser_session_id = browser_session.persistent_browser_session_id if browser_session else None
    return workflow_run_status_response.model_copy(
        update={"browser_session_id": browser_session_id or workflow_run_status_response.browser_session_id}
    )


async def _read_workflow_and_run(
    workflow_run_id: str, current_org: Organization, cap_output_values: bool
) -> tuple[WorkflowRunWithWorkflowResponse, RunStatusLinkCapture]:
    # The route needs run read access; the agent definition it also returns needs agent read access.
    if not await app.AGENT_FUNCTION.role_allows(get_request_principal(), "workflow.read"):
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="Your role can't read this agent.")
    with (
        browser_session_artifact_read(get_request_principal()),
        capture_run_status_links(splits_large_outputs=True) as captured,
    ):
        response = await run_service.coalesce_in_flight(
            run_service.build_workflow_and_run_from_workflow_run_id,
            current_org.organization_id,
            workflow_run_id,
            cap_output_values,
        )
    response = _copy_for_redaction(response)
    await _redact_browser_session_addresses([response], current_org.organization_id)
    response.workflow = response.workflow.model_copy(deep=True)
    await _redact_inaccessible_workflow_credential_ids([response.workflow])
    response = response.model_copy(update={"workflow": mask_workflow_for_api(response.workflow)})
    return response, captured


@base_router.get(
    "/workflows/runs/{workflow_run_id}",
    include_in_schema=False,
)
@base_router.get(
    "/workflows/runs/{workflow_run_id}/",
    include_in_schema=False,
)
async def get_workflow_and_run_from_workflow_run_id(
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> WorkflowRunWithWorkflowResponse:
    analytics.capture("skyvern-oss-agent-workflow-run-get")
    response, captured = await _read_workflow_and_run(
        workflow_run_id, current_org, caps_run_response_values(x_user_agent)
    )
    note_returned_run_status_links(response, captured)
    if captured.large_outputs is not None:
        return captured.large_outputs.response(response)  # type: ignore[return-value]
    return response


@legacy_base_router.get(
    "/workflows/{workflow_id}/runs/{workflow_run_id}/timeline",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_run_timeline",
    },
)
@legacy_base_router.get(
    "/workflows/{workflow_id}/runs/{workflow_run_id}/timeline/",
    include_in_schema=False,
)
async def get_workflow_run_timeline(
    workflow_run_id: str,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(20, ge=1, le=MAX_PAGE_SIZE),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> list[WorkflowRunTimeline]:
    return await _flatten_workflow_run_timeline(
        current_org.organization_id, workflow_run_id, cap_output_values=caps_run_response_values(x_user_agent)
    )


@legacy_base_router.get(
    "/workflows/runs/{workflow_run_id}",
    response_model=WorkflowRunResponseBase,
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_run",
    },
)
@legacy_base_router.get(
    "/workflows/runs/{workflow_run_id}/",
    response_model=WorkflowRunResponseBase,
    include_in_schema=False,
)
async def get_workflow_run(
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> WorkflowRunResponseBase:
    analytics.capture("skyvern-oss-agent-workflow-run-get")
    with (
        browser_session_artifact_read(get_request_principal()),
        capture_run_status_links(splits_large_outputs=True) as captured,
    ):
        response = await run_service.coalesce_in_flight(
            _build_workflow_run,
            current_org.organization_id,
            workflow_run_id,
            caps_run_response_values(x_user_agent),
        )
    response = _copy_for_redaction(response)
    await _redact_browser_session_addresses([response], current_org.organization_id)
    note_returned_run_status_links(response, captured)
    if captured.large_outputs is not None:
        return captured.large_outputs.response(response)  # type: ignore[return-value]
    return response


async def _build_workflow_run(
    organization_id: str, workflow_run_id: str, cap_output_values: bool
) -> WorkflowRunResponseBase:
    async with app.DATABASE.Session.reading():
        return await app.WORKFLOW_SERVICE.build_workflow_run_status_response_by_workflow_id(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            cap_output_values=cap_output_values,
        )


@legacy_base_router.get(
    "/workflows",
    response_model=list[Workflow],
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflows",
    },
)
@legacy_base_router.get(
    "/workflows/",
    response_model=list[Workflow],
    include_in_schema=False,
)
@base_router.get(
    "/workflows",
    response_model=list[Workflow],
    tags=["Agents"],
    summary="Get all agents",
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflows",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": GET_WORKFLOWS_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": GET_WORKFLOWS_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
)
@base_router.get("/workflows/", response_model=list[Workflow], include_in_schema=False)
async def get_workflows(
    response: Response,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(10, ge=1, le=MAX_PAGE_SIZE),
    only_saved_tasks: bool = Query(False),
    only_workflows: bool = Query(False),
    only_templates: bool = Query(False),
    search_key: str | None = Query(
        None,
        description=(
            "Case-insensitive substring search across: workflow title, folder name, "
            "and parameter metadata (key, description, default_value). "
            "A workflow is returned if any of these fields match. "
            "Soft-deleted parameter definitions are excluded. "
            "Takes precedence over the deprecated `title` parameter."
        ),
        examples=["my_workflow", "login_url", "production"],
    ),
    title: str = Query(
        "",
        deprecated=True,
        description="Deprecated: use search_key instead. Falls back to title-only search if search_key is not provided.",
    ),
    folder_id: str | None = Query(None, description="Filter workflows by folder ID"),
    status: Annotated[list[WorkflowStatus] | None, Query()] = None,
    tags: Annotated[
        list[str] | None,
        Query(
            max_length=20,
            description=(
                "Filter by tags. Each term is a label (`production`), a group (`env:*`), "
                "or a group:label (`env:prod`). Repeat the param or comma-separate "
                "(`?tags=env:prod,env:staging`). AND across distinct terms, OR within a group's "
                "labels (`?tags=customer:acme,env:prod,env:staging` -> customer=acme AND env in "
                "(prod, staging)). A label term matches the value across any/no group. "
                "Matches current tag values only. Not supported with `template=true`."
            ),
            examples=["env:prod", "production", "env:*", "customer:acme,env:prod"],
        ),
    ] = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    template: bool = Query(False),
    include_total: Annotated[bool, Query(include_in_schema=False)] = False,
) -> list[Workflow]:
    """
    Get all workflows with the latest version for the organization.

    Search semantics:
    - If `search_key` is provided, its value is used as a unified search term for
      `workflows.title`, `folders.title`, and workflow parameter metadata (key, description, and default_value for
      `WorkflowParameterModel`).
    - Falls back to deprecated `title` (title-only search) if `search_key` is not provided.
    - Parameter metadata search excludes soft-deleted parameter rows across all parameter tables.
    """
    analytics.capture("skyvern-oss-agent-workflows-get")

    # Determine the effective search term: prioritize search_key, fallback to title
    effective_search = search_key or (title if title else None)

    effective_statuses = status if status else list(DEFAULT_LISTED_WORKFLOW_STATUSES)

    workflow_tags = await _parse_and_gate_tag_filter_terms(tags, current_org)

    if template and workflow_tags:
        # Templates are global; tags are org-scoped, so the two can't combine.
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="tags filter is not supported with template=true",
        )

    if template:
        global_workflows_permanent_ids = await app.STORAGE.retrieve_global_workflows()
        if not global_workflows_permanent_ids:
            return []
        workflows = await app.WORKFLOW_SERVICE.get_workflows_by_permanent_ids(
            workflow_permanent_ids=global_workflows_permanent_ids,
            page=page,
            page_size=page_size,
            search_key=effective_search or "",
            statuses=effective_statuses,
        )
        return await _workflows_for_reader(workflows, current_org.organization_id)

    if only_saved_tasks and only_workflows:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="only_saved_tasks and only_workflows cannot be used together",
        )

    workflows = await app.WORKFLOW_SERVICE.get_workflows_by_organization_id(
        organization_id=current_org.organization_id,
        page=page,
        page_size=page_size,
        only_saved_tasks=only_saved_tasks,
        only_workflows=only_workflows,
        only_templates=only_templates,
        search_key=effective_search,
        folder_id=folder_id,
        statuses=effective_statuses,
        workflow_tags=workflow_tags or None,
    )
    if include_total:
        await _add_list_total_headers(
            response,
            app.DATABASE.workflows.count_workflows_by_organization_id(
                organization_id=current_org.organization_id,
                only_saved_tasks=only_saved_tasks,
                only_workflows=only_workflows,
                only_templates=only_templates,
                search_key=effective_search,
                folder_id=folder_id,
                statuses=effective_statuses,
                workflow_tags=workflow_tags or None,
            ),
            list_name="workflows",
            organization_id=current_org.organization_id,
            filters=_runs_list_filter_names(
                only_saved_tasks=only_saved_tasks,
                only_workflows=only_workflows,
                only_templates=only_templates,
                search_key=effective_search,
                folder_id=folder_id,
                status=status,
                tags=tags,
            ),
        )
    return await _workflows_for_reader(workflows, current_org.organization_id)


async def _workflows_for_reader(workflows: Sequence[Workflow], organization_id: str | None) -> list[Workflow]:
    visible = [workflow_for_reader(workflow, organization_id) for workflow in workflows]
    await _redact_inaccessible_workflow_credential_ids(visible)
    return [mask_workflow_for_api(workflow) for workflow in visible]


async def client_visible_workflow(workflow: Workflow) -> Workflow:
    """A copy of a saved agent as its own organization reads it."""
    [visible] = await _workflows_for_reader([workflow.model_copy(deep=True)], workflow.organization_id)
    return visible


async def _redact_inaccessible_workflow_credential_ids(workflows: Sequence[Workflow]) -> None:
    workflow_parameters = [
        (
            workflow.workflow_definition.parameters,
            {
                parameter.key
                for parameter in workflow.workflow_definition.parameters
                if isinstance(parameter, WorkflowParameter)
                and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
            },
        )
        for workflow in workflows
    ]
    credential_ids: set[str] = set()
    for parameters, parameter_keys in workflow_parameters:
        for parameter in parameters:
            if isinstance(parameter, CredentialParameter):
                credential_ids.update(
                    credential_id
                    for credential_id in (
                        parameter.credential_id if parameter.credential_id not in parameter_keys else None,
                        *(parameter.credential_ids or []),
                        *(parameter.fallback_credential_ids or []),
                    )
                    if credential_id
                )
            elif (
                isinstance(parameter, WorkflowParameter)
                and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
                and isinstance(parameter.default_value, str)
                and parameter.default_value
            ):
                credential_ids.add(parameter.default_value)
    if not credential_ids:
        return

    principal = get_request_principal()
    try:
        accessible_ids = await app.AGENT_FUNCTION.accessible_credential_ids(
            principal, "credential.read", credential_ids
        )
    except Exception:
        LOG.warning(
            "Workflow credential visibility check failed; redacting credential references",
            organization_id=principal.organization_id if principal else None,
            exc_info=True,
        )
        accessible_ids = set()

    for parameters, parameter_keys in workflow_parameters:
        for parameter in parameters:
            if isinstance(parameter, CredentialParameter):
                if parameter.credential_id not in accessible_ids and parameter.credential_id not in parameter_keys:
                    parameter.credential_id = ""
                if parameter.credential_ids is not None:
                    parameter.credential_ids = [
                        credential_id for credential_id in parameter.credential_ids if credential_id in accessible_ids
                    ]
                if parameter.fallback_credential_ids is not None:
                    parameter.fallback_credential_ids = [
                        credential_id
                        for credential_id in parameter.fallback_credential_ids
                        if credential_id in accessible_ids
                    ]
            elif (
                isinstance(parameter, WorkflowParameter)
                and parameter.workflow_parameter_type == WorkflowParameterType.CREDENTIAL_ID
                and isinstance(parameter.default_value, str)
                and parameter.default_value not in accessible_ids
            ):
                parameter.default_value = None


@base_router.put(
    "/workflows/{workflow_permanent_id}/template",
    tags=["Agents"],
    include_in_schema=False,
)
async def set_workflow_template_status(
    workflow_permanent_id: str,
    is_template: bool = Query(...),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> dict:
    """
    Set or unset a workflow as a template.

    Template status is stored at the workflow_permanent_id level (not per-version),
    meaning all versions of a workflow share the same template status.
    """
    result = await app.WORKFLOW_SERVICE.set_template_status(
        organization_id=current_org.organization_id,
        workflow_permanent_id=workflow_permanent_id,
        is_template=is_template,
    )
    await record_request_audit_event(
        current_org.organization_id,
        "workflow.update",
        "workflow",
        workflow_permanent_id,
        changed_fields=("is_template",),
    )
    return result


@legacy_base_router.get(
    "/workflows/templates",
    response_model=list[Workflow],
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_templates",
    },
)
@legacy_base_router.get(
    "/workflows/templates/",
    response_model=list[Workflow],
    include_in_schema=False,
)
async def get_workflow_templates() -> list[Workflow]:
    global_workflows_permanent_ids = await app.STORAGE.retrieve_global_workflows()

    if not global_workflows_permanent_ids:
        return []

    workflows = await app.WORKFLOW_SERVICE.get_workflows_by_permanent_ids(
        workflow_permanent_ids=global_workflows_permanent_ids,
        statuses=[WorkflowStatus.published, WorkflowStatus.draft],
    )

    return await _workflows_for_reader(workflows, None)


@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}",
    response_model=Workflow,
    include_in_schema=False,
)
@legacy_base_router.get("/workflows/{workflow_permanent_id}/", response_model=Workflow, include_in_schema=False)
@base_router.get(
    "/workflows/{workflow_permanent_id}",
    response_model=Workflow,
    tags=["Agents"],
    summary="Get an agent by id",
    description=(
        "Fetch a single agent definition by its permanent id, optionally pinned to a specific version. "
        "Returns the agent's blocks, parameters, and metadata."
    ),
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow",
    },
)
@base_router.get("/workflows/{workflow_permanent_id}/", response_model=Workflow, include_in_schema=False)
async def get_workflow(
    workflow_permanent_id: str,
    # Annotated, not Query(None, ...): this function is also called directly in Python, where
    # a Query default would become the runtime value and reach the database as a bind param.
    version: Annotated[int | None, Query(ge=1, le=MAX_INT4)] = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    template: bool = Query(False),
) -> Workflow:
    analytics.capture("skyvern-oss-agent-workflows-get")
    if template:
        if workflow_permanent_id not in await app.STORAGE.retrieve_global_workflows():
            raise InvalidTemplateWorkflowPermanentId(workflow_permanent_id=workflow_permanent_id)

    workflow = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=None if template else current_org.organization_id,
        version=version,
    )
    if not template:
        principal = get_request_principal()
        viewer_id = human_user_id(principal, current_org.organization_id)
        if principal and principal.auth_kind in INTERACTIVE_HUMAN_AUTH_KINDS and viewer_id:
            marker = workflow.requested_by
            workflow.viewer_has_saved = viewer_saved_workflow(
                marker, workflow.edited_for, workflow.edited_by, viewer_id
            )
            workflow.saved_by_another_person = bool(
                marker
                and marker.startswith(WORKFLOW_HUMAN_SAVE)
                and marker[len(WORKFLOW_HUMAN_SAVE) :]
                and marker != f"{WORKFLOW_HUMAN_SAVE}{viewer_id}"
            )

        async def _is_copilot_authored() -> bool:
            if EMBER_RUN_CREATOR in (workflow.created_by, workflow.edited_by):
                return True
            return await app.DATABASE.workflows.is_ember_authored(
                workflow_permanent_id=workflow_permanent_id,
                organization_id=current_org.organization_id,
            )

        async def _original_creators() -> dict[str, str | None] | None:
            try:
                # Same creator lookup the delete ownership check uses.
                return await app.DATABASE.workflows.get_workflow_original_creators(
                    {workflow_permanent_id}, current_org.organization_id
                )
            except Exception:
                LOG.warning(
                    "Agent creator lookup failed; returning the agent without its creator",
                    workflow_permanent_id=workflow_permanent_id,
                    organization_id=current_org.organization_id,
                    exc_info=True,
                )
                return None

        copilot_authored, default_engine, original_creators = await asyncio.gather(
            _is_copilot_authored(),
            effective_default_engine(workflow_permanent_id, current_org.organization_id),
            _original_creators(),
        )
        workflow.copilot_authored = copilot_authored
        workflow.set_effective_default_engine(default_engine)
        # On a failed lookup the field stays omitted, so the UI leaves Delete to the server's check.
        if original_creators is not None:
            workflow.set_original_created_by(original_creators.get(workflow_permanent_id))
    [visible] = await _workflows_for_reader([workflow], current_org.organization_id)
    return visible


@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/versions",
    response_model=list[Workflow],
    include_in_schema=False,
)
@legacy_base_router.get(
    "/workflows/{workflow_permanent_id}/versions/", response_model=list[Workflow], include_in_schema=False
)
@base_router.get(
    "/workflows/{workflow_permanent_id}/versions",
    response_model=list[Workflow],
    tags=["Agents"],
    summary="Get agent versions",
    openapi_extra={
        "x-fern-sdk-method-name": "get_workflow_versions",
    },
)
@base_router.get("/workflows/{workflow_permanent_id}/versions/", response_model=list[Workflow], include_in_schema=False)
async def get_workflow_versions(
    workflow_permanent_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    template: bool = Query(False),
) -> list[Workflow]:
    """
    Get all versions of a workflow by its permanent ID.
    """
    analytics.capture("skyvern-oss-agent-workflow-versions-get")
    if template:
        if workflow_permanent_id not in await app.STORAGE.retrieve_global_workflows():
            raise InvalidTemplateWorkflowPermanentId(workflow_permanent_id=workflow_permanent_id)

    workflows = await app.WORKFLOW_SERVICE.get_workflow_versions_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=None if template else current_org.organization_id,
    )
    return await _workflows_for_reader(workflows, current_org.organization_id)


@base_router.post(
    "/workflows/{workflow_permanent_id}/browser_session/reset_profile",
    status_code=http_status.HTTP_204_NO_CONTENT,
    tags=["Agents"],
    summary="Reset persisted browser profile",
    openapi_extra={"x-hidden": True},
    description=(
        "Clear the persisted browser profile for a workflow that uses `Save & Reuse Session`. "
        "The next run will start from a fresh browser state. Use when a saved profile is corrupted."
    ),
    operation_id="reset_workflow_browser_profile",
    responses={
        204: {"description": "Successfully cleared persisted browser profile"},
        404: {"description": "Workflow not found"},
        500: {"description": "Storage deletion failed; retry"},
    },
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/browser_session/reset_profile/",
    status_code=http_status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/browser_session/refresh",
    status_code=http_status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
@base_router.post(
    "/workflows/{workflow_permanent_id}/browser_session/refresh/",
    status_code=http_status.HTTP_204_NO_CONTENT,
    include_in_schema=False,
)
async def reset_workflow_browser_profile(
    workflow_permanent_id: str = Path(
        ...,
        description="The permanent ID of the workflow. Starts with `wpid_`.",
        examples=["wpid_123"],
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> None:
    analytics.capture("skyvern-oss-agent-workflow-browser-profile-reset")
    # Verify the workflow exists and belongs to the caller's organization.
    await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=current_org.organization_id,
    )
    LOG.info(
        "Resetting persisted browser profile for workflow",
        organization_id=current_org.organization_id,
        workflow_permanent_id=workflow_permanent_id,
    )
    try:
        # Include soft-deleted rows: their segment digests still address legacy archives
        # that would otherwise survive the reset and reseed state on the next run.
        managed_profiles = await app.DATABASE.browser_sessions.list_managed_browser_profiles_for_workflow(
            organization_id=current_org.organization_id,
            workflow_permanent_id=workflow_permanent_id,
            include_deleted=True,
        )
        await app.STORAGE.delete_browser_session(
            organization_id=current_org.organization_id,
            workflow_permanent_id=workflow_permanent_id,
        )
        segment_digests = {
            profile.browser_profile_key_digest for profile in managed_profiles if profile.browser_profile_key_digest
        }
        for digest in segment_digests:
            await app.STORAGE.delete_browser_session(
                organization_id=current_org.organization_id,
                workflow_permanent_id=build_workflow_browser_session_storage_key_from_digest(
                    workflow_permanent_id, digest
                ),
            )
        for profile in managed_profiles:
            if profile.deleted_at is not None:
                continue
            await app.STORAGE.delete_browser_profile(
                organization_id=current_org.organization_id,
                profile_id=profile.browser_profile_id,
                hard_delete=True,
            )
            await app.DATABASE.browser_sessions.delete_browser_profile(
                profile_id=profile.browser_profile_id,
                organization_id=current_org.organization_id,
            )
    except SkyvernHTTPException:
        raise
    except Exception as exc:
        LOG.exception(
            "Failed to reset persisted browser profile for workflow",
            organization_id=current_org.organization_id,
            workflow_permanent_id=workflow_permanent_id,
        )
        raise SkyvernHTTPException(
            message="Failed to clear the persisted browser profile. Please retry the reset operation.",
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
        ) from exc
    await record_request_audit_event(
        current_org.organization_id,
        "workflow.update",
        "workflow",
        workflow_permanent_id,
        changed_fields=("saved_browser_profile",),
    )


@legacy_base_router.post(
    "/suggest/{ai_suggestion_type}",
    include_in_schema=False,
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "suggest",
    },
)
@legacy_base_router.post("/suggest/{ai_suggestion_type}/", include_in_schema=False)
async def suggest(
    ai_suggestion_type: AISuggestionType,
    data: AISuggestionRequest,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> AISuggestionBase:
    prompt = build_data_schema_prompt(data.input, data.context)

    try:
        new_ai_suggestion = await app.DATABASE.workflow_params.create_ai_suggestion(
            organization_id=current_org.organization_id,
            ai_suggestion_type=ai_suggestion_type,
        )

        llm_response = await app.LLM_API_HANDLER(
            prompt=prompt.user_prompt,
            system_prompt=prompt.system_prompt,
            ai_suggestion=new_ai_suggestion,
            prompt_name="suggest-data-schema",
            organization_id=current_org.organization_id,
        )
        parsed_ai_suggestion = AISuggestionBase.model_validate(llm_response)
        if repeats_instructions(parsed_ai_suggestion.output, prompt):
            LOG.warning(
                "Refused a data schema suggestion that repeats its instructions",
                organization_id=current_org.organization_id,
                ai_suggestion_id=new_ai_suggestion.ai_suggestion_id,
            )
            raise HTTPException(
                status_code=400,
                detail="Could not suggest a data schema for this description. Describe only the data to extract.",
            )
        parsed_ai_suggestion.output = cap_descriptions(parsed_ai_suggestion.output)

        return parsed_ai_suggestion

    except LLMProviderError:
        LOG.error("Failed to suggest data schema", exc_info=True)
        raise HTTPException(status_code=400, detail="Failed to suggest data schema. Please try again later.")


@legacy_base_router.post(
    "/generate/task",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "generate_task",
    },
)
@legacy_base_router.post("/generate/task/", include_in_schema=False)
async def generate_task(
    data: GenerateTaskRequest,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> TaskGeneration:
    analytics.capture("skyvern-oss-agent-generate-task")
    return await task_v1_service.generate_task(
        user_prompt=data.prompt,
        organization=current_org,
    )


@legacy_base_router.put(
    "/organizations",
    tags=["server"],
    openapi_extra={
        "x-fern-sdk-method-name": "update_organization",
    },
)
@legacy_base_router.put(
    "/organizations",
    include_in_schema=False,
)
async def update_organization(
    org_update: OrganizationUpdate,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _request_authorization: None = Depends(require_request_actions(frozenset({"organization.settings.update"}))),
) -> Organization:
    if "slug" in org_update.model_fields_set and org_update.slug is None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Organization slug cannot be cleared.",
        )

    if org_update.webhook_callback_url and org_update.webhook_callback_url != current_org.webhook_callback_url:
        org_update.webhook_callback_url = validate_webhook_url(
            org_update.webhook_callback_url, field_name="webhook_callback_url"
        )

    # Validate the per-org artifact URL expiry against the same bounds the
    # signing helper clamps to. Reject out-of-range values at the API edge so
    # users see a clear 400 instead of a silently clamped value persisting in
    # the DB. The clear flag and a non-null override are mutually exclusive —
    # the repo prefers the clear flag, but reject the ambiguity here too.
    if org_update.artifact_url_expiry_seconds is not None and not org_update.clear_artifact_url_expiry_seconds:
        if (
            org_update.artifact_url_expiry_seconds < ARTIFACT_URL_EXPIRY_SECONDS_MIN
            or org_update.artifact_url_expiry_seconds > ARTIFACT_URL_EXPIRY_SECONDS_MAX
        ):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"artifact_url_expiry_seconds must be between "
                    f"{ARTIFACT_URL_EXPIRY_SECONDS_MIN} and {ARTIFACT_URL_EXPIRY_SECONDS_MAX} seconds"
                ),
            )
    if org_update.clear_artifact_url_expiry_seconds and org_update.artifact_url_expiry_seconds is not None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=(
                "clear_artifact_url_expiry_seconds cannot be combined with a non-null "
                "artifact_url_expiry_seconds — pick one"
            ),
        )
    if org_update.clear_max_steps_per_workflow_run and org_update.max_steps_per_workflow_run is not None:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=(
                "clear_max_steps_per_workflow_run cannot be combined with a non-null "
                "max_steps_per_workflow_run — pick one"
            ),
        )
    for field_name, llm_key, clear_llm_key in [
        ("default_llm_key", org_update.default_llm_key, org_update.clear_default_llm_key),
        (
            "default_secondary_llm_key",
            org_update.default_secondary_llm_key,
            org_update.clear_default_secondary_llm_key,
        ),
    ]:
        if clear_llm_key and llm_key is not None:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"clear_{field_name} cannot be combined with a non-null {field_name} — pick one",
            )
        if llm_key is not None and (
            not is_custom_llm_key(llm_key)
            or not await ensure_custom_llm_registered_for_org(
                llm_key.removeprefix(CUSTOM_LLM_KEY_PREFIX),
                current_org.organization_id,
                app.DATABASE,
            )
        ):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"{field_name} must reference a valid custom LLM for this organization",
            )

    stored_org = await app.DATABASE.organizations.get_organization(current_org.organization_id)
    comparison_org = stored_org or current_org
    changed_fields: set[str] = set()
    for request_field, organization_field in ORGANIZATION_UPDATE_AUDIT_FIELD_MAP.items():
        requested_value = getattr(org_update, request_field)
        if request_field.startswith("clear_"):
            changed = requested_value and getattr(comparison_org, organization_field) is not None
        else:
            changed = requested_value is not None and requested_value != getattr(comparison_org, organization_field)
        if changed:
            changed_fields.add(organization_field)

    try:
        updated = await app.DATABASE.organizations.update_organization(
            current_org.organization_id,
            slug=org_update.slug,
            update_slug="slug" in org_update.model_fields_set,
            max_steps_per_run=org_update.max_steps_per_run,
            max_steps_per_workflow_run=org_update.max_steps_per_workflow_run,
            clear_max_steps_per_workflow_run=org_update.clear_max_steps_per_workflow_run,
            max_retries_per_step=org_update.max_retries_per_step,
            webhook_callback_url=org_update.webhook_callback_url,
            artifact_url_expiry_seconds=org_update.artifact_url_expiry_seconds,
            clear_artifact_url_expiry_seconds=org_update.clear_artifact_url_expiry_seconds,
            default_llm_key=org_update.default_llm_key,
            clear_default_llm_key=org_update.clear_default_llm_key,
            default_secondary_llm_key=org_update.default_secondary_llm_key,
            clear_default_secondary_llm_key=org_update.clear_default_secondary_llm_key,
        )
    except IntegrityError as exc:
        if "slug" not in org_update.model_fields_set or not is_org_slug_unique_violation(exc):
            raise
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="Organization slug is already in use.",
        ) from exc

    org_auth_service.invalidate_cached_org(current_org.organization_id)
    app.ARTIFACT_MANAGER.invalidate_cached_artifact_url_expiry(current_org.organization_id)
    if changed_fields:
        await record_request_audit_event(
            current_org.organization_id,
            "organization.settings.update",
            "organization",
            current_org.organization_id,
            changed_fields=tuple(sorted(changed_fields)),
        )
    return updated


@legacy_base_router.get(
    "/organizations",
    tags=["server"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_organizations",
    },
)
@legacy_base_router.get(
    "/organizations/",
    include_in_schema=False,
)
async def get_organizations(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> GetOrganizationsResponse:
    return GetOrganizationsResponse(organizations=[current_org])


@legacy_base_router.get(
    "/organizations/me",
    tags=["server"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_current_organization",
    },
)
@legacy_base_router.get(
    "/organizations/me/",
    include_in_schema=False,
)
async def get_current_organization(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Organization:
    return current_org


@legacy_base_router.get(
    "/organizations/{organization_id}/apikeys/",
    tags=["server"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_api_keys",
    },
)
@legacy_base_router.get(
    "/organizations/{organization_id}/apikeys",
    include_in_schema=False,
)
async def get_api_keys(
    organization_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org_with_api_token),
    _request_authorization: None = Depends(require_request_actions(frozenset({"api_key.list"}))),
    principal: RequestPrincipal | None = Depends(get_request_principal),
) -> GetOrganizationAPIKeysResponse:
    reject_non_admin_api_key_secret_access(principal)
    if organization_id != current_org.organization_id:
        raise HTTPException(status_code=403, detail="You do not have permission to access this organization")
    api_keys = []
    org_auth_token = await app.DATABASE.organizations.get_valid_org_auth_token(
        organization_id, OrganizationAuthTokenType.api.value
    )
    if org_auth_token:
        if (
            principal is not None
            and principal.auth_kind == AuthKind.api_key
            and principal.api_key_token_id != org_auth_token.id
        ):
            raise HTTPException(
                status_code=403,
                detail="Only a signed-in person or the default API key itself can read the default API key",
            )
        api_keys.append(org_auth_token)
    return GetOrganizationAPIKeysResponse(api_keys=api_keys)


@base_router.post(
    "/upload_file",
    tags=["Files"],
    summary="Upload a file",
    description=(
        "Upload a file to Skyvern storage so runs can reference it as an input. Returns the file id, its "
        "storage URI, a presigned download URL, and the expiry implied by the requested retention period."
    ),
    openapi_extra={
        "x-fern-sdk-method-name": "upload_file",
    },
    include_in_schema=True,
    response_model=UploadFileResponse,
)
@base_router.post("/upload_file/", include_in_schema=False)
@legacy_base_router.post("/upload_file", include_in_schema=False)
@legacy_base_router.post("/upload_file/", include_in_schema=False)
async def upload_file(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    file: UploadFile = Depends(_validate_upload),
    retention_days: Annotated[
        int | None,
        Form(
            description=(
                "Number of days to keep the file before it is deleted automatically. "
                "Omit to keep the file until the organization's data retention policy removes it."
            ),
        ),
    ] = None,
) -> UploadFileResponse:
    # Validated before the upload so a rejected retention period never leaves bytes behind.
    try:
        uploaded_file, presigned_url = await uploaded_file_service.save_uploaded_file(
            file=file,
            organization_id=current_org.organization_id,
            retention_days=retention_days,
        )
    except uploaded_file_service.InvalidRetentionPeriod as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except uploaded_file_service.UploadStorageError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    return UploadFileResponse(
        s3_uri=uploaded_file.storage_uri,
        presigned_url=presigned_url,
        file_id=uploaded_file.file_id,
        expires_at=uploaded_file.expires_at,
    )


@base_router.delete(
    "/files/{file_id}",
    tags=["Files"],
    openapi_extra={
        "x-fern-sdk-method-name": "delete_file",
    },
    status_code=204,
)
@base_router.delete("/files/{file_id}/", include_in_schema=False)
async def delete_file(
    file_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> Response:
    """Delete a previously uploaded file.

    A file that does not exist, was already deleted, or belongs to another organization all
    answer 404 alike — the endpoint must not tell a caller whether someone else's file id
    exists.
    """
    deleted = await uploaded_file_service.delete_uploaded_file(
        file_id=file_id, organization_id=current_org.organization_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"File {file_id} not found")
    return Response(status_code=204)


@base_router.get("/files/{file_id}/pages", response_model=FilePages, include_in_schema=False)
@base_router.get("/files/{file_id}/pages/", response_model=FilePages, include_in_schema=False)
async def get_file_pages(
    request: Request,
    file_id: str,
    workflow_run_id: str,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    first_page: Annotated[int, Query(ge=1)] = 1,
) -> FilePages:
    with browser_session_artifact_read(get_request_principal()):
        upload = await file_pages_service.get_run_upload(file_id, workflow_run_id, current_org.organization_id)
    pages = await cancel_on_disconnect(request, file_pages_service.get_pages(upload, first_page))
    note_read("workflow_run", workflow_run_id, "uploaded_file", artifact_id=file_id)
    return pages


@base_router.get(
    "/files/{file_id}/signed-url",
    tags=["Files"],
    response_model=UploadedFileSignedUrl,
    summary="Mint a short-lived URL for a file a workflow names",
    description=(
        "Mint an inline URL of at most one hour for an uploaded PNG, JPEG, GIF or WebP image of up to 4 MiB that "
        "the named workflow version references. Any other file answers 404."
    ),
    responses={404: {"description": "The workflow, its reference or the file is not available"}},
    include_in_schema=False,
)
@base_router.get("/files/{file_id}/signed-url/", response_model=UploadedFileSignedUrl, include_in_schema=False)
async def get_file_signed_url(
    file_id: str,
    workflow_permanent_id: str = Query(..., description="The workflow whose definition names the file"),
    version: Annotated[
        int | None, Query(ge=1, le=MAX_INT4, description="The workflow version; the latest when omitted")
    ] = None,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> UploadedFileSignedUrl:
    await _enforce_folder_access("workflow.read", {"workflow_permanent_id": workflow_permanent_id})
    try:
        workflow = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
            workflow_permanent_id=workflow_permanent_id,
            organization_id=current_org.organization_id,
            version=version,
        )
    except WorkflowNotFound:
        raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE) from None
    if file_id not in {named for _, named in block_image_ids(workflow.workflow_definition.blocks)}:
        raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE)
    # The file must belong to the workflow's organization, not only be named by it.
    signed = await uploaded_file_service.mint_file_url(file_id=file_id, organization_id=workflow.organization_id)
    if signed is None:
        raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE)
    return signed


@legacy_v2_router.post(
    "/tasks",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "run_task_v2",
    },
)
@legacy_v2_router.post(
    "/tasks/",
    include_in_schema=False,
)
@legacy_v2_router.post("/otp-bound/tasks", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
@legacy_v2_router.post("/otp-bound/tasks/", include_in_schema=False, dependencies=[OTP_BOUND_ROUTE])
async def run_task_v2(
    request: Request,
    background_tasks: BackgroundTasks,
    data: TaskV2Request,
    caller: org_auth_service.CallerContext = Depends(org_auth_service.get_current_caller_context),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_max_iterations_override: Annotated[int | str | None, Header()] = None,
    x_max_steps_override: Annotated[int | str | None, Header()] = None,
    x_user_agent: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    _require_unambiguous_otp_admission(request, data.otp_request_id)
    _require_strict_local_browser_inputs(data, data.otp_request_id)
    task_v1_service.reject_masked_extra_http_headers(data.extra_http_headers)
    organization = caller.organization
    if x_max_iterations_override or x_max_steps_override:
        LOG.info(
            "Overriding max steps for task v2",
            max_iterations_override=x_max_iterations_override,
            max_steps_override=x_max_steps_override,
        )
    await PermissionCheckerFactory.get_instance().check(organization, browser_session_id=data.browser_session_id)
    await app.RATE_LIMITER.rate_limit_submit_run(organization.organization_id)

    legacy_v2_trigger_type = workflow_run_trigger_type_from_user_agent(x_user_agent)
    try:
        task_v2 = await task_v2_service.initialize_task_v2(
            organization=organization,
            user_prompt=data.user_prompt,
            user_url=str(data.url) if data.url else None,
            totp_identifier=data.totp_identifier,
            totp_verification_url=data.totp_verification_url,
            otp_request_id=data.otp_request_id,
            webhook_callback_url=data.webhook_callback_url,
            proxy_location=data.proxy_location,
            publish_workflow=data.publish_workflow,
            create_task_run=True,
            extracted_information_schema=data.extracted_information_schema,
            error_code_mapping=data.error_code_mapping,
            max_screenshot_scrolling_times=data.max_screenshot_scrolls,
            browser_session_id=data.browser_session_id,
            extra_http_headers=data.extra_http_headers,
            cdp_connect_headers=data.cdp_connect_headers,
            browser_address=data.browser_address,
            workflow_system_prompt=data.workflow_system_prompt,
            model=data.model,
            run_with=data.run_with,
            trigger_type=legacy_v2_trigger_type,
            created_by=user_id,
        )
    except task_v2_service.InvalidTaskV2ModelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except OTPRequestAlreadyBoundError as e:
        raise HTTPException(status_code=409, detail="otp_request_id is already bound to another run") from e
    except MissingBrowserAddressError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except LLMProviderError:
        LOG.error("LLM failure to initialize task v2", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Skyvern LLM failure to initialize task v2. Please try again later."
        )
    analytics.capture("skyvern-oss-agent-task-v2", data={"url": task_v2.url})
    try:
        await AsyncExecutorFactory.get_executor().execute_task_v2(
            request=request,
            background_tasks=background_tasks,
            organization_id=organization.organization_id,
            task_v2_id=task_v2.observer_cruise_id,
            max_steps_override=x_max_steps_override,
            max_iterations_override=x_max_iterations_override,
            browser_session_id=data.browser_session_id,
        )
    except (Exception, asyncio.CancelledError):
        await _fail_unclaimed_strict_task_v2(task_v2, organization.organization_id)
        raise
    _schedule_task_run_created(
        background_tasks,
        organization_id=organization.organization_id,
        run_id=task_v2.observer_cruise_id,
        run_type=RunType.task_v2,
        caller_type=caller.caller_type,
    )
    await _redact_browser_session_addresses(
        [task_v2], organization.organization_id, task_v2_browser_session_id=data.browser_session_id
    )
    return task_v2.model_dump(by_alias=True)


@legacy_v2_router.get(
    "/tasks/{task_id}",
    tags=["agent"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_task_v2",
    },
)
@legacy_v2_router.get(
    "/tasks/{task_id}/",
    include_in_schema=False,
)
async def get_task_v2(
    task_id: str,
    organization: Organization = Depends(org_auth_service.get_current_org),
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> dict[str, Any]:
    task_v2 = await task_v2_service.get_task_v2(task_id, organization.organization_id)
    if not task_v2:
        raise HTTPException(status_code=404, detail=f"Task v2 {task_id} not found")
    # RunRouter resolves a tsk_v2_* URL through this endpoint before redirecting, so an
    # uncapped output freezes the tab on exactly the payloads the run-detail reads bound.
    if caps_run_response_values(x_user_agent):
        task_v2 = capped_task_v2(task_v2)
    browser_session_id = task_v2.browser_session_id
    if task_v2.browser_address and not browser_session_id:
        for runnable_id in (task_v2.workflow_run_id, task_v2.observer_cruise_id):
            if runnable_id:
                browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session_by_runnable_id(
                    runnable_id=runnable_id, organization_id=organization.organization_id
                )
                if browser_session:
                    browser_session_id = browser_session.persistent_browser_session_id
                    break
    with browser_session_artifact_read(get_request_principal()):
        access = await browser_session_artifact_access(
            organization.organization_id,
            session_ids=[browser_session_id, task_v2.browser_session_id],
            workflow_run_id=task_v2.workflow_run_id,
            runnable_ids=[task_v2.observer_cruise_id],
        )
        descendant_denied = bool(
            task_v2.workflow_run_id
            and not (await child_run_artifact_access(organization.organization_id, task_v2.workflow_run_id)).allowed
        )
        if descendant_denied:
            task_v2 = redact_descendant_entity(task_v2, preserve=TASK_V2_METADATA)
        elif not access.allowed:
            task_v2 = access.redact_output(task_v2)
    await _redact_browser_session_addresses(
        [task_v2], organization.organization_id, task_v2_browser_session_id=browser_session_id
    )
    return task_v2.model_dump(by_alias=True)


async def _flatten_workflow_run_timeline_recursive(
    timeline: WorkflowRunTimeline,
    organization_id: str,
    cap_output_values: bool = False,
    downloads: TimelineDownloads | None = None,
) -> list[WorkflowRunTimeline]:
    """
    Recursively flatten a timeline item and its children, handling TaskV2 blocks.

    TaskV2 blocks are replaced with their internal workflow run blocks.
    Other blocks (like ForLoop) are kept with their children recursively processed.
    """
    result: list[WorkflowRunTimeline] = []

    # Check if this is a TaskV2 block that needs to be flattened
    if timeline.block and timeline.block.block_type == BlockType.TaskV2:
        if timeline.block.block_workflow_run_id:
            # Recursively flatten the TaskV2's internal workflow run
            nested_timeline = await _flatten_workflow_run_timeline(
                organization_id=organization_id,
                workflow_run_id=timeline.block.block_workflow_run_id,
                cap_output_values=cap_output_values,
                downloads=downloads,
            )

            def inherit_attempt(item: WorkflowRunTimeline) -> WorkflowRunTimeline:
                return item.model_copy(
                    update={
                        "attempt": timeline.attempt,
                        "children": [inherit_attempt(child) for child in item.children],
                    }
                )

            flattened = [inherit_attempt(item) for item in nested_timeline]
            # One copy is enough to find the replaced block; thought rows never carry it. A nested task_v2
            # already put its own block on that row, so the outer one is added after it.
            first_block_row = next((index for index, item in enumerate(flattened) if item.block), None)
            if first_block_row is not None:
                row = flattened[first_block_row]
                flattened[first_block_row] = row.model_copy(
                    update={"task_v2_blocks": [*(row.task_v2_blocks or []), timeline.block]}
                )
            else:
                flattened.append(timeline)
            result.extend(flattened)
        else:
            LOG.warning(
                "Block workflow run id is not set for task_v2 block",
                workflow_run_block_id=timeline.block.workflow_run_block_id if timeline.block else None,
                organization_id=organization_id,
            )
            result.append(timeline)
    else:
        # For non-TaskV2 blocks, process children recursively to handle nested TaskV2 blocks
        new_children = []
        if timeline.children:
            for child in timeline.children:
                child_results = await _flatten_workflow_run_timeline_recursive(
                    timeline=child,
                    organization_id=organization_id,
                    cap_output_values=cap_output_values,
                    downloads=downloads,
                )
                new_children.extend(child_results)

        # Create a new timeline with processed children
        processed_timeline = WorkflowRunTimeline(
            type=timeline.type,
            attempt=timeline.attempt,
            block=timeline.block,
            thought=timeline.thought,
            children=new_children,
            created_at=timeline.created_at,
            modified_at=timeline.modified_at,
        )
        result.append(processed_timeline)

    return result


async def _flatten_workflow_run_timeline(
    organization_id: str,
    workflow_run_id: str,
    cap_output_values: bool = False,
    task_v2: TaskV2 | None = None,
    downloads: TimelineDownloads | None = None,
) -> list[WorkflowRunTimeline]:
    """
    Get the timeline workflow runs including the nested workflow runs in a flattened list
    """
    # Every nested run of one response shares one download comparison budget and one attempt read per run.
    downloads = downloads or TimelineDownloads()

    # None means not looked up yet, not that the run has no task v2.
    task_v2_obj = task_v2 or await app.DATABASE.observer.get_task_v2_by_workflow_run_id(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    # get all the workflow run blocks
    workflow_run_block_timeline = await app.WORKFLOW_SERVICE.get_workflow_run_timeline(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        cap_output_values=cap_output_values,
        downloads=downloads,
    )

    # Recursively flatten the timeline, handling TaskV2 blocks at any nesting level
    final_workflow_run_block_timeline = []
    for timeline in workflow_run_block_timeline:
        if not timeline.block:
            continue

        flattened = await _flatten_workflow_run_timeline_recursive(
            timeline=timeline,
            organization_id=organization_id,
            cap_output_values=cap_output_values,
            downloads=downloads,
        )
        final_workflow_run_block_timeline.extend(flattened)

    def as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    if task_v2_obj and task_v2_obj.observer_cruise_id:
        thought_timeline = await task_v2_service.get_thought_timelines(
            task_v2_id=task_v2_obj.observer_cruise_id,
            organization_id=organization_id,
            cap_output_values=cap_output_values,
            workflow_run_id=workflow_run_id,
        )
        attempt_rows = await downloads.read_attempts(workflow_run_id)
        block_attempts: dict[str, int] = {}

        def collect_block_attempts(items: list[WorkflowRunTimeline]) -> None:
            for item in items:
                if item.block is not None:
                    block_attempts[item.block.workflow_run_block_id] = item.attempt
                collect_block_attempts(item.children)

        collect_block_attempts(final_workflow_run_block_timeline)
        started_attempts = sorted(
            (row for row in attempt_rows if row.started_at is not None),
            key=lambda row: as_utc(row.started_at) if row.started_at is not None else datetime.min.replace(tzinfo=UTC),
        )

        def thought_attempt(thought: Any) -> int:
            if thought.workflow_run_block_id in block_attempts:
                return block_attempts[thought.workflow_run_block_id]
            thought_time = as_utc(thought.created_at)
            for index, attempt_row in enumerate(started_attempts):
                started_at = attempt_row.started_at
                if started_at is None:
                    continue
                started_at = as_utc(started_at)
                next_started_at = started_attempts[index + 1].started_at if index + 1 < len(started_attempts) else None
                if next_started_at is not None:
                    next_started_at = as_utc(next_started_at)
                if thought_time >= started_at and (next_started_at is None or thought_time < next_started_at):
                    return attempt_row.attempt_number
            return 1

        thought_timeline = [
            timeline.model_copy(update={"attempt": thought_attempt(timeline.thought)})
            if timeline.thought is not None
            else timeline
            for timeline in thought_timeline
        ]
        final_workflow_run_block_timeline.extend(thought_timeline)
    final_workflow_run_block_timeline.sort(key=lambda x: as_utc(x.created_at), reverse=True)
    marked_values = await redacted_input_values_for_stored_run(workflow_run_id)
    await log_if_mask_changes_step_address(
        final_workflow_run_block_timeline, marked_values, organization_id, workflow_run_id
    )
    return mask_redacted_inputs_in_timeline(final_workflow_run_block_timeline, marked_values)
