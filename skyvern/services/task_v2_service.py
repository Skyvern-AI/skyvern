import ast
import asyncio
import copy
import json
import string
import sys
import textwrap
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypedDict

import structlog
from opentelemetry import trace as otel_trace
from sqlalchemy.exc import OperationalError

from skyvern.config import settings
from skyvern.constants import MINI_GOAL_TEMPLATE
from skyvern.errors.errors import UserDefinedError, filter_to_user_defined_codes
from skyvern.exceptions import (
    BROWSER_CONNECTION_LOST_ERROR_CODE,
    BrowserSessionNotFound,
    FailedToSendWebhook,
    MissingBrowserState,
    ScreenshotTargetClosed,
    TaskTerminationError,
    TaskV2NotFound,
    UrlGenerationFailure,
    get_user_facing_exception_message,
)
from skyvern.forge import app
from skyvern.forge.antibot_evidence import run_prompt_evidence_str
from skyvern.forge.failure_classifier import (
    HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE,
    bounded_failure_categories,
    failure_category_for_exception_name,
    with_root_user_errors,
)
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import (
    LLMAPIHandlerFactory,
    get_org_aware_primary_llm_api_handler,
)
from skyvern.forge.sdk.api.llm.custom_llm_registry import (
    CustomLLMNotFoundError,
    ensure_custom_llm_model_registered_for_org,
)
from skyvern.forge.sdk.api.llm.exceptions import EmptyLLMResponseError, InvalidLLMResponseFormat
from skyvern.forge.sdk.api.llm.utils import llm_response_log_metadata
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.core import aiohttp_helper, skyvern_context
from skyvern.forge.sdk.core.hashing import generate_url_hash
from skyvern.forge.sdk.core.security import generate_skyvern_webhook_signature
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db import unstored_run_texts
from skyvern.forge.sdk.db.enums import WorkflowBuildSource, WorkflowRunTriggerType
from skyvern.forge.sdk.executor.run_liveness import (
    acquire_run_lease,
    run_lease_final_write_blocked,
    run_lease_lost,
    run_lease_tasks_enabled,
    track_run,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.persistent_browser_sessions import unusable_browser_session_error
from skyvern.forge.sdk.schemas.task_v2 import (
    TASK_V2_TIMEOUT_WEBHOOK_DELIVERED_SENTINEL,
    TaskV2,
    TaskV2Metadata,
    TaskV2Status,
    Thought,
    ThoughtScenario,
    ThoughtType,
)
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunTimeline, WorkflowRunTimelineType
from skyvern.forge.sdk.services.browser_session_artifacts import (
    TASK_V2_METADATA,
    THOUGHT_METADATA,
    browser_session_artifact_access,
    browser_session_artifact_system_read,
    child_run_artifact_access,
    redact_descendant_entity,
)
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.trace import traced
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext, secret_input_placeholders
from skyvern.forge.sdk.workflow.exceptions import InsecureCodeDetected
from skyvern.forge.sdk.workflow.models.block import (
    BlockTypeVar,
    CodeBlock,
    ExtractionBlock,
    ForLoopBlock,
    NavigationBlock,
    TaskBlock,
    UrlBlock,
)
from skyvern.forge.sdk.workflow.models.parameter import PARAMETER_TYPE, ContextParameter
from skyvern.forge.sdk.workflow.models.workflow import (
    Workflow,
    WorkflowRequestBody,
    WorkflowRun,
    WorkflowRunStatus,
    workflow_definition_sha256,
)
from skyvern.forge.sdk.workflow.response_value_caps import (
    is_non_completed_envelope,
    truncate_oversized_response_text,
    truncate_oversized_response_value,
)
from skyvern.schemas.proxy_location import runtime_proxy_location
from skyvern.schemas.runs import (
    ProxyLocationInput,
    RunEngine,
    RunStatus,
    RunType,
    TaskRunRequest,
    TaskRunResponse,
)
from skyvern.schemas.workflows import (
    BLOCK_YAML_TYPES,
    PARAMETER_YAML_TYPES,
    BlockResult,
    BlockStatus,
    CodeBlockYAML,
    ContextParameterYAML,
    ExtractionBlockYAML,
    ForLoopBlockYAML,
    NavigationBlockYAML,
    TaskBlockYAML,
    UrlBlockYAML,
    WorkflowCreateYAMLRequest,
    WorkflowDefinitionYAML,
    WorkflowStatus,
)
from skyvern.services import planner_levers
from skyvern.services.webhook_delivery import (
    deliver_webhook_with_retries,
    describe_delivery_error,
    format_http_log_reason,
    status_code_from_exception,
    stored_http_failure_reason,
    stored_no_response_failure_reason,
)
from skyvern.utils.deferred_cleanup import finish_cleanup_deferring_cancellation
from skyvern.utils.prompt_engine import load_prompt_with_elements
from skyvern.utils.strings import generate_random_string
from skyvern.utils.url_validators import validate_fetch_url
from skyvern.webeye.actions.actions import ActionType
from skyvern.webeye.browser_errors import BrowserUnresponsiveError
from skyvern.webeye.browser_state import BrowserState, get_browser_connection_loss
from skyvern.webeye.scraper.scraped_page import ScrapedPage
from skyvern.webeye.utils.page import SkyvernFrame, build_open_tabs_context, capture_open_tab_screenshots

LOG = structlog.get_logger()


@dataclass
class _TerminalHold:
    # The deferred send's success marker; None while nothing was deferred.
    success_marker: str | None = None
    # The snapshot this run's own conditional terminal write returned, which owns its final diagnostic.
    workflow_run: WorkflowRun | None = None


# Task v2 ids whose terminal webhook run_task_v2 sends itself after cleanup. Only run_task_v2 sets it; every other
# sender delivers immediately.
_deferred_task_v2_webhooks: ContextVar[dict[str, _TerminalHold] | None] = ContextVar(
    "deferred_task_v2_webhooks", default=None
)


def _hold_terminal_write(task_v2_id: str, workflow_run_id: str) -> Callable[[WorkflowRun], None]:
    def hold(written: WorkflowRun) -> None:
        deferred = _deferred_task_v2_webhooks.get()
        if deferred is not None and task_v2_id in deferred and written.workflow_run_id == workflow_run_id:
            deferred[task_v2_id].workflow_run = written

    return hold


DEFAULT_WORKFLOW_TITLE = "New Workflow"
RANDOM_STRING_POOL = string.ascii_letters + string.digits
# Maximum number of planning iterations for TaskV2
# This limits how many times the LLM can plan and execute actions
DEFAULT_MAX_ITERATIONS = 50

# Cap a navigate block's recovered terminal output: task_history is re-fed to the
# planner every iteration, so an unbounded reasoning blob would grow context.
NAVIGATE_TERMINAL_OUTPUT_MAX_CHARS = 2000
# Structured (dict/list) output can't be sliced without corrupting it; one that exceeds
# this is dropped entirely rather than written uncapped to task_history.
NAVIGATE_STRUCTURED_OUTPUT_MAX_CHARS = 10 * NAVIGATE_TERMINAL_OUTPUT_MAX_CHARS


class InvalidTaskV2ModelError(ValueError):
    pass


async def _validate_task_v2_model_for_org(organization: Organization, model: dict[str, Any] | None) -> None:
    if not model:
        return

    model_name = model.get("model_name")
    if not isinstance(model_name, str):
        return

    try:
        await ensure_custom_llm_model_registered_for_org(
            model_name,
            organization.organization_id,
            app.DATABASE,
        )
    except CustomLLMNotFoundError as e:
        raise InvalidTaskV2ModelError("Custom LLM model not found for organization") from e


def _get_task_v2_llm_api_handler(task_v2: TaskV2) -> Any:
    return LLMAPIHandlerFactory.get_override_llm_api_handler(
        task_v2.llm_key, default=get_org_aware_primary_llm_api_handler()
    )


def _generate_data_extraction_schema_for_loop(loop_values_key: str) -> dict:
    return {
        "type": "object",
        "properties": {
            loop_values_key: {
                "type": "array",
                "description": 'User will later iterate through this array of values to achieve their "big goal" in the web. In each iteration, the user will try to take the same actions in the web but with a different value of its own. If the value is a url link, make sure it is a full url with http/https protocol, domain and path if any, based on the current url. For examples: \n1. When the goal is "Open up to 10 links from an ecomm search result page, and extract information like the price of each product.", user will iterate through an array of product links or URLs. In each iteration, the user will go to the linked page and extrat price information of the product. As a result, the array consists of 10 product urls scraped from the search result page.\n2. When the goal is "download 10 documents found on a page", user will iterate through an array of document names. In each iteration, the user will use a different value variant to start from the same page (the existing page) and take actions based on the variant. As a result, the array consists of up to 10 document names scraped from the page that the user wants to download.',
                "items": {"type": "string", "description": "The relevant value"},
            },
            "is_loop_value_link": {
                "type": "boolean",
                "description": "true if the loop_values is an array of urls to be visited for each task. false if the loop_values is an array of non-link values to be used in each task (for each task they start from the same page / link).",
            },
        },
    }


async def _summarize_max_steps_failure_reason(
    task_v2: TaskV2,
    organization_id: str,
    browser_state: BrowserState | None,
    task_history: list[dict] | None = None,
) -> tuple[str, list[dict] | None, list[UserDefinedError]]:
    """
    Summarize the failure reason for the task v2, and the root's own error codes that match it.
    """
    try:
        assert task_v2.workflow_run_id is not None

        if browser_state is None:
            return "Failed to start browser", None, []

        page = await browser_state.get_working_page()
        if page is None:
            return "Failed to get the current browser page", None, []

        screenshots = await SkyvernFrame.take_split_screenshots(
            page=page,
            url=str(task_v2.url),
            draw_boxes=False,
            engine_selection=browser_state.engine_selection,
        )

        run_blocks = await app.DATABASE.observer.get_workflow_run_blocks(
            workflow_run_id=task_v2.workflow_run_id,
            organization_id=organization_id,
        )

        history = [f"{idx + 1}. {block.description} -- {block.status}" for idx, block in enumerate(run_blocks[::-1])]
        if not app.AGENT_FUNCTION.may_record_runs(organization_id):
            # Such an organization's blocks have no description.
            history = [
                f"{idx + 1}. {record['task']} -- {record['status']}" for idx, record in enumerate(task_history or [])
            ]

        thought = await app.DATABASE.observer.create_thought(
            task_v2_id=task_v2.observer_cruise_id,
            organization_id=task_v2.organization_id,
            workflow_run_id=task_v2.workflow_run_id,
            workflow_id=task_v2.workflow_id,
            workflow_permanent_id=task_v2.workflow_permanent_id,
            thought_type=ThoughtType.failure_describe,
            thought_scenario=ThoughtScenario.failure_describe,
        )

        context = skyvern_context.ensure_context()
        prompt = prompt_engine.load_prompt(
            template="task_v2_summarize-max-steps-reason",
            block_cnt=len(run_blocks),
            navigation_goal=task_v2.prompt,
            history=history,
            # The root's own codes only; the blocks it generated never receive them.
            error_code_mapping_str=json.dumps(task_v2.error_code_mapping) if task_v2.error_code_mapping else None,
            antibot_evidence_str=(
                run_prompt_evidence_str(task_v2.workflow_run_id, task_v2.started_at or task_v2.created_at)
                if task_v2.error_code_mapping
                else None
            ),
            local_datetime=datetime.now(context.tz_info).isoformat(),
        )

        json_response = await _get_task_v2_llm_api_handler(task_v2)(
            prompt=prompt,
            screenshots=screenshots,
            prompt_name="task_v2_summarize-max-steps-reason",
            thought=thought,
            system_prompt=task_v2.workflow_system_prompt,
        )
        return (
            json_response.get("reasoning", ""),
            bounded_failure_categories(json_response.get("failure_categories")),
            _root_user_errors(task_v2, json_response.get("errors")),
        )
    except Exception:
        LOG.warning("Failed to summarize the failure reason for task v2", exc_info=True)
        return "", None, []


def _root_user_errors(task_v2: TaskV2, raw: object) -> list[UserDefinedError]:
    if not task_v2.error_code_mapping or not isinstance(raw, list):
        return []
    parsed: list[UserDefinedError] = []
    for error in raw:
        try:
            parsed.append(UserDefinedError.model_validate(error))
        except Exception:
            LOG.warning("Dropped a malformed root user-defined error", task_v2_id=task_v2.observer_cruise_id)
    kept, dropped = filter_to_user_defined_codes(parsed, task_v2.error_code_mapping)
    if dropped:
        LOG.warning(
            "Dropped LLM-returned error codes not in the root's error_code_mapping",
            task_v2_id=task_v2.observer_cruise_id,
            dropped_count=len(dropped),
        )
    # Masked with the run's registered secrets, as the errors[] aggregation masks them, before the rows are
    # stored: the finalized webhook and API read them after the run's context is gone.
    run_id = task_v2.workflow_run_id
    run_context = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(run_id) if run_id else None
    if not isinstance(run_context, WorkflowRunContext):
        return kept
    return [
        UserDefinedError.model_validate(
            {**error.model_dump(), "reasoning": run_context.mask_secrets_in_reasoning(error.reasoning)}
        )
        for error in kept
    ]


async def _handle_task_v2_termination(
    task_v2_id: str,
    organization_id: str,
    workflow_run_id: str,
    workflow_id: str,
    workflow_permanent_id: str,
    termination_reason: str | None,
    iteration: int,
    source: str | None = None,
    failure_category: list[dict] | None = None,
) -> TaskV2:
    """
    Handle task v2 termination by creating a termination thought and marking the task as terminated.

    Args:
        task_v2_id: The task v2 ID
        organization_id: The organization ID
        workflow_run_id: The workflow run ID
        workflow_id: The workflow ID
        workflow_permanent_id: The workflow permanent ID
        termination_reason: The reason for termination (from LLM response)
        iteration: The current iteration number
        source: Optional source identifier (e.g., "completion_check")

    Returns:
        The updated TaskV2 object with terminated status
    """
    log_message = "Task v2 should terminate"
    if source:
        log_message = f"Task v2 should terminate according to {source}"
    log_message += " - goal is impossible to achieve"

    LOG.info(
        log_message,
        iteration=iteration,
        workflow_run_id=workflow_run_id,
        termination_reason=termination_reason,
    )

    # Create a dedicated termination thought for UI visibility
    termination_thought = await app.DATABASE.observer.create_thought(
        task_v2_id=task_v2_id,
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        workflow_id=workflow_id,
        workflow_permanent_id=workflow_permanent_id,
        thought_type=ThoughtType.termination,
        thought_scenario=ThoughtScenario.termination,
        thought=termination_reason or "Task goal is impossible to achieve",
    )

    output: dict[str, Any] = {
        "should_terminate": True,
        "termination_reason": termination_reason,
        "iteration": iteration,
    }
    if source:
        output["source"] = source

    await app.DATABASE.observer.update_thought(
        thought_id=termination_thought.observer_thought_id,
        organization_id=organization_id,
        output=output,
    )

    resolved_failure_category = failure_category or app.AGENT_FUNCTION.classify_failure(
        termination_reason, status=TaskV2Status.terminated
    )
    LOG.info(
        "Task failure classified",
        task_v2_id=task_v2_id,
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        task_status="terminated",
        failure_category=resolved_failure_category,
        primary_failure_category=resolved_failure_category[0].get("category") if resolved_failure_category else None,
        failure_category_source="llm" if failure_category else "code_level",
        failure_category_path="v2_terminate",
    )
    task_v2 = await mark_task_v2_as_terminated(
        task_v2_id=task_v2_id,
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        failure_reason=termination_reason or "Task goal is impossible to achieve",
        failure_category=resolved_failure_category,
    )

    return task_v2


async def initialize_task_v2(
    organization: Organization,
    user_prompt: str,
    user_url: str | None = None,
    proxy_location: ProxyLocationInput = None,
    totp_identifier: str | None = None,
    totp_verification_url: str | None = None,
    otp_request_id: str | None = None,
    webhook_callback_url: str | None = None,
    publish_workflow: bool = False,
    parent_workflow_run_id: str | None = None,
    extracted_information_schema: dict | list | str | None = None,
    error_code_mapping: dict | None = None,
    workflow_system_prompt: str | None = None,
    create_task_run: bool = False,
    model: dict[str, Any] | None = None,
    max_screenshot_scrolling_times: int | None = None,
    browser_session_id: str | None = None,
    browser_profile_id: str | None = None,
    start_fresh_browser: bool = False,
    extra_http_headers: dict[str, str] | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    browser_address: str | None = None,
    run_with: str | None = None,
    trigger_type: WorkflowRunTriggerType | None = None,
    created_by: str | None = None,
) -> TaskV2:
    if totp_identifier is not None and not totp_identifier.strip():
        totp_identifier = None
    await _validate_task_v2_model_for_org(organization, model)
    if user_url:
        user_url = await asyncio.to_thread(validate_fetch_url, user_url)
    if browser_session_id:
        # The workflow run created below refuses this too, but only after the task and its workflow exist.
        browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
            session_id=browser_session_id,
            organization_id=organization.organization_id,
        )
        if not browser_session:
            raise BrowserSessionNotFound(browser_session_id=browser_session_id)
        unusable = unusable_browser_session_error(
            browser_session, refused_at_submission=True, submission_path="task_v2"
        )
        if unusable is not None:
            raise unusable

    # TaskV2Block creates its task row before the backing workflow row exists. Resolve the immutable parent marker
    # first so the task never enters the database unmarked and cannot replace the strict context with None.
    if parent_workflow_run_id is not None:
        parent_workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(
            parent_workflow_run_id,
            organization_id=organization.organization_id,
        )
        if parent_workflow_run is None:
            raise ValueError(f"Parent workflow run not found: {parent_workflow_run_id}")
        if otp_request_id is None:
            otp_request_id = parent_workflow_run.otp_request_id
        elif otp_request_id != parent_workflow_run.otp_request_id:
            raise ValueError("Task-v2 OTP request marker does not match its parent workflow run")

    task_v2 = await app.DATABASE.observer.create_task_v2(
        prompt=user_prompt,
        url=user_url if user_url else None,
        organization_id=organization.organization_id,
        totp_verification_url=totp_verification_url,
        totp_identifier=totp_identifier,
        otp_request_id=otp_request_id,
        webhook_callback_url=webhook_callback_url,
        proxy_location=proxy_location,
        extracted_information_schema=extracted_information_schema,
        error_code_mapping=error_code_mapping,
        workflow_system_prompt=workflow_system_prompt,
        model=model,
        max_screenshot_scrolling_times=max_screenshot_scrolling_times,
        extra_http_headers=extra_http_headers,
        cdp_connect_headers=cdp_connect_headers,
        browser_address=browser_address,
        run_with=run_with,
        parent_workflow_run_id=parent_workflow_run_id,
    )
    # set task_v2_id in context
    context = skyvern_context.current()
    if context:
        context.task_v2_id = task_v2.observer_cruise_id
        context.run_id = context.run_id or task_v2.observer_cruise_id
        context.max_screenshot_scrolls = max_screenshot_scrolling_times

    # create workflow and workflow run
    max_steps_override = 10
    try:
        workflow_status = WorkflowStatus.published if publish_workflow else WorkflowStatus.auto_generated
        new_workflow = await app.WORKFLOW_SERVICE.create_empty_workflow(
            organization,
            title=DEFAULT_WORKFLOW_TITLE,  # default title is updated as the first step of the task
            proxy_location=proxy_location,
            status=workflow_status,
            max_screenshot_scrolling_times=max_screenshot_scrolling_times,
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            run_with=run_with,
        )
        workflow_run = await app.WORKFLOW_SERVICE.setup_workflow_run(
            request_id=None,
            workflow_request=WorkflowRequestBody(
                max_screenshot_scrolls=max_screenshot_scrolling_times,
                otp_request_id=otp_request_id,
                browser_session_id=browser_session_id,
                browser_profile_id=browser_profile_id,
                start_fresh_browser=start_fresh_browser,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=cdp_connect_headers,
                browser_address=browser_address,
                run_with=run_with,
            ),
            workflow_permanent_id=new_workflow.workflow_permanent_id,
            organization=organization,
            version=None,
            max_steps_override=max_steps_override,
            parent_workflow_run_id=parent_workflow_run_id,
            trigger_type=trigger_type,
            created_by=created_by,
        )
    except Exception:
        LOG.error("Failed to setup cruise workflow run", exc_info=True)
        # fail the workflow run
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=task_v2.workflow_run_id,
            failure_reason="Skyvern failed to setup the workflow run",
            organization_id=organization.organization_id,
        )
        raise
    except asyncio.CancelledError:
        # setup_workflow_run fails its own strict run; the Task V2 row has no other owner to fail it.
        if otp_request_id is not None:
            await finish_cleanup_deferring_cancellation(
                lambda: mark_task_v2_as_failed(
                    task_v2_id=task_v2.observer_cruise_id,
                    failure_reason="Skyvern failed to setup the workflow run",
                    organization_id=organization.organization_id,
                ),
                task_v2_id=task_v2.observer_cruise_id,
            )
        raise

    # update observer cruise
    try:
        task_v2 = await app.DATABASE.observer.update_task_v2(
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=workflow_run.workflow_run_id,
            workflow_id=new_workflow.workflow_id,
            workflow_permanent_id=new_workflow.workflow_permanent_id,
            organization_id=organization.organization_id,
        )
        if create_task_run:
            await app.DATABASE.tasks.create_task_run(
                task_run_type=RunType.task_v2,
                organization_id=organization.organization_id,
                run_id=task_v2.observer_cruise_id,
                title=new_workflow.title,
                url=task_v2.url,
                url_hash=generate_url_hash(task_v2.url) if task_v2.url else None,
                status=RunStatus.queued,
            )
    except Exception:
        LOG.warning("Failed to update task 2.0", exc_info=True)
        # fail the workflow run
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=workflow_run.workflow_run_id,
            failure_reason="Skyvern failed to update the task 2.0 after initializing the workflow run",
            organization_id=organization.organization_id,
        )
        raise
    except asyncio.CancelledError:
        if otp_request_id is not None:
            await finish_cleanup_deferring_cancellation(
                lambda: mark_task_v2_as_failed(
                    task_v2_id=task_v2.observer_cruise_id,
                    workflow_run_id=workflow_run.workflow_run_id,
                    failure_reason="Skyvern failed to update the task 2.0 after initializing the workflow run",
                    organization_id=organization.organization_id,
                ),
                task_v2_id=task_v2.observer_cruise_id,
            )
        raise

    return task_v2


async def initialize_task_v2_metadata(
    organization: Organization,
    task_v2: TaskV2,
    workflow: Workflow,
    workflow_run: WorkflowRun,
    user_prompt: str | None,
    current_browser_url: str | None,
    user_url: str | None,
) -> TaskV2:
    thought = await app.DATABASE.observer.create_thought(
        task_v2_id=task_v2.observer_cruise_id,
        organization_id=organization.organization_id,
        thought_type=ThoughtType.metadata,
        thought_scenario=ThoughtScenario.generate_metadata,
    )

    metadata_prompt = prompt_engine.load_prompt(
        "task_v2_generate_metadata",
        user_goal=user_prompt,
        current_browser_url=current_browser_url or "about:blank",
        user_url=user_url,
    )
    metadata_response = await _get_task_v2_llm_api_handler(task_v2)(
        prompt=metadata_prompt,
        thought=thought,
        prompt_name="task_v2_generate_metadata",
        system_prompt=task_v2.workflow_system_prompt,
    )

    # validate
    LOG.info("Initialized task v2 initial response", **llm_response_log_metadata(metadata_response))
    url: str = user_url or metadata_response.get("url", "")
    if not url:
        raise UrlGenerationFailure()
    title: str = metadata_response.get("title", DEFAULT_WORKFLOW_TITLE)
    metadata = TaskV2Metadata(
        url=url,
        workflow_title=title,
    )
    metadata.url = await asyncio.to_thread(validate_fetch_url, metadata.url)

    try:
        await app.DATABASE.observer.update_thought(
            thought_id=thought.observer_thought_id,
            organization_id=organization.organization_id,
            workflow_run_id=workflow_run.workflow_run_id,
            workflow_id=workflow.workflow_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            thought=metadata_response.get("thoughts", ""),
            output=metadata.model_dump(),
        )
    except Exception:
        LOG.warning("Failed to update thought", exc_info=True)

    if not app.AGENT_FUNCTION.may_record_runs(organization.organization_id) and workflow_run.parent_workflow_run_id:
        if unstored := unstored_run_texts.recall(task_v2.observer_cruise_id, task_v2.observer_cruise_id):
            unstored["url"] = metadata.url
        return task_v2.model_copy(update={"url": metadata.url})

    # update workflow & tasks with the inferred title and url
    try:
        await app.DATABASE.workflows.update_workflow(
            workflow_id=workflow.workflow_id,
            organization_id=organization.organization_id,
            title=metadata.workflow_title,
        )
        task_v2 = await app.DATABASE.observer.update_task_v2(
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=workflow_run.workflow_run_id,
            workflow_id=workflow.workflow_id,
            workflow_permanent_id=workflow.workflow_permanent_id,
            url=metadata.url,
            organization_id=organization.organization_id,
        )
        task_run = await app.DATABASE.tasks.get_run(
            run_id=task_v2.observer_cruise_id, organization_id=organization.organization_id
        )
        if task_run:
            await app.DATABASE.tasks.update_task_run(
                organization_id=organization.organization_id,
                run_id=task_v2.observer_cruise_id,
                title=metadata.workflow_title,
                url=metadata.url,
                url_hash=generate_url_hash(metadata.url),
            )
    except Exception:
        LOG.warning("Failed to update task 2.0", exc_info=True)
        # fail the workflow run
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=workflow_run.workflow_run_id,
            failure_reason="Skyvern failed to update the task 2.0 after initializing the workflow run",
            organization_id=organization.organization_id,
        )
        raise

    return task_v2


@traced(name="skyvern.task_v2.run")
async def run_task_v2(
    organization: Organization,
    task_v2_id: str,
    request_id: str | None = None,
    max_steps_override: str | int | None = None,
    max_iterations_override: str | int | None = None,
    browser_session_id: str | None = None,
) -> TaskV2:
    organization_id = organization.organization_id
    try:
        task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
    except Exception:
        LOG.error(
            "Failed to get task v2",
            task_v2_id=task_v2_id,
            organization_id=organization_id,
            exc_info=True,
        )
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id,
            organization_id=organization_id,
            failure_reason="Failed to get task v2",
        )
    if not task_v2:
        LOG.error("Task v2 not found", task_v2_id=task_v2_id, organization_id=organization_id)
        raise TaskV2NotFound(task_v2_id=task_v2_id)
    await _validate_task_v2_model_for_org(organization, getattr(task_v2, "model", None))

    workflow, workflow_run = None, None
    parent_context = skyvern_context.current()
    current_run_id = parent_context.run_id if parent_context and parent_context.run_id else task_v2_id
    # Carry trigger_type, use_flex_llm_routing, and the execution-start transient-UI capture arm
    # forward from the parent context (set in scripts/run_task_v2.py at worker boot). scoped() takes
    # a wholesale replacement context, so any field not copied here is dropped for the scope; without
    # the arm fields the boot resolution would be lost and TaskV2 would re-resolve (or run off) before
    # its first capture.
    context = SkyvernContext(
        organization_id=organization_id,
        organization_name=organization.organization_name,
        org_default_llm_key=organization.default_llm_key,
        org_default_secondary_llm_key=organization.default_secondary_llm_key,
        org_age=parent_context.org_age
        if parent_context and parent_context.org_age is not None
        else skyvern_context.compute_org_age(organization.created_at),
        root_workflow_run_id=parent_context.root_workflow_run_id if parent_context else None,
        task_v2_id=task_v2_id,
        run_id=current_run_id,
        otp_request_id=task_v2.otp_request_id,
        request_id=request_id,
        browser_session_id=browser_session_id,
        loop_internal_state=copy.deepcopy(parent_context.loop_internal_state) if parent_context else None,
        new_account_passwords=parent_context.new_account_passwords if parent_context else {},
        new_account_password_sites=parent_context.new_account_password_sites if parent_context else {},
        trigger_type=parent_context.trigger_type if parent_context else None,
        use_flex_llm_routing=parent_context.use_flex_llm_routing if parent_context else False,
        consecutive_captcha_timeouts=parent_context.consecutive_captcha_timeouts if parent_context else 0,
        # The parent run body's asyncio.timeout stays binding inside this scope; dropping the
        # deadline would let long-blocking work (e.g. a throttled vendor create) wait past it
        # and be cancelled instead of giving up in time to degrade.
        max_elapsed_deadline=parent_context.max_elapsed_deadline if parent_context else None,
        preserve_transient_ui_capture=parent_context.preserve_transient_ui_capture if parent_context else None,
        preserve_transient_ui_capture_resolved=(
            parent_context.preserve_transient_ui_capture_resolved if parent_context else False
        ),
    )
    context.register_new_account_passwords()
    # SKY-7005: scoped() restores the parent context on exit, preserving
    # loop_internal_state so per-iteration download filtering continues to
    # work for subsequent blocks in the same loop iteration.
    with (
        skyvern_context.scoped(context, propagate_captcha_timeout=True),
        browser_session_artifact_system_read(),
        track_run(task_v2.workflow_run_id, "workflow_run") if task_v2.workflow_run_id else nullcontext(),
        unstored_run_texts.forgotten_at_exit(),
    ):
        if task_v2.workflow_run_id:
            if not await acquire_run_lease(task_v2.workflow_run_id) or await run_lease_lost(task_v2.workflow_run_id):
                return task_v2
        # Cleanup closes the HAR and records the final diagnostic, so the terminal webhook waits for it.
        deferred = {task_v2_id: _TerminalHold()}
        deferral = _deferred_task_v2_webhooks.set(deferred)
        try:
            workflow, workflow_run, task_v2 = await run_task_v2_helper(
                organization=organization,
                task_v2=task_v2,
                request_id=request_id,
                max_steps_override=max_steps_override,
                max_iterations_override=max_iterations_override,
                browser_session_id=browser_session_id,
            )
        except TaskTerminationError as e:
            task_v2 = await mark_task_v2_as_terminated(
                task_v2_id=task_v2_id,
                workflow_run_id=task_v2.workflow_run_id,
                organization_id=organization_id,
                failure_reason=e.message,
            )
            LOG.info("Task v2 is terminated", task_v2_id=task_v2_id, failure_reason=e.message)
        except OperationalError:
            LOG.error("Database error when running task v2", exc_info=True)
            task_v2 = await mark_task_v2_as_failed(
                task_v2_id,
                workflow_run_id=task_v2.workflow_run_id,
                failure_reason="Database error when running task 2.0",
                organization_id=organization_id,
            )
        except Exception as e:
            LOG.error("Failed to run task v2", exc_info=True)
            failure_reason = f"Failed to run task 2.0: {str(e)}"
            unresponsive = isinstance(e, BrowserUnresponsiveError)
            task_v2 = await mark_task_v2_as_failed(
                task_v2_id,
                workflow_run_id=task_v2.workflow_run_id,
                failure_reason=failure_reason,
                organization_id=organization_id,
                failure_category=failure_category_for_exception_name(type(e).__name__) if unresponsive else None,
            )
        finally:
            try:
                if task_v2.workflow_id and not workflow:
                    workflow = await app.WORKFLOW_SERVICE.get_workflow(
                        task_v2.workflow_id, organization_id=organization_id
                    )
                if task_v2.workflow_run_id and not workflow_run:
                    workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(
                        task_v2.workflow_run_id, organization_id=organization_id
                    )
                if workflow and workflow_run and workflow_run.parent_workflow_run_id is None:
                    await app.WORKFLOW_SERVICE.clean_up_workflow(
                        workflow=workflow,
                        workflow_run=workflow_run,
                        browser_session_id=browser_session_id,
                        close_browser_on_completion=browser_session_id is None and not workflow_run.browser_address,
                        need_call_webhook=False,
                        final_diagnostic_owner=deferred[task_v2_id].workflow_run,
                    )
                else:
                    LOG.warning("Workflow or workflow run not found")
            finally:
                _deferred_task_v2_webhooks.reset(deferral)
                mirror_cancelled = False
                try:
                    task_v2 = await _mirror_final_diagnostic(task_v2, deferred[task_v2_id].workflow_run)
                except asyncio.CancelledError:
                    mirror_cancelled = True
                if (marker := deferred[task_v2_id].success_marker) is not None:
                    await send_task_v2_webhook(task_v2, success_marker=marker)
                # A cancelled mirror never hides a cleanup failure already on its way out.
                if mirror_cancelled and sys.exc_info()[0] is None:
                    raise asyncio.CancelledError

    return task_v2


async def _mirror_final_diagnostic(task_v2: TaskV2, owner: WorkflowRun | None) -> TaskV2:
    """``task_v2`` reloaded with the workflow run's final diagnostic mirrored onto it, for its API and webhook alike.
    Only the execution ``owner`` wrote is mirrored; the reload happens either way."""
    try:
        if (
            owner is not None
            and owner.finished_at is not None
            and task_v2.workflow_run_id == owner.workflow_run_id
            and task_v2.organization_id
        ):
            run = await app.DATABASE.workflow_runs.get_workflow_run(
                task_v2.workflow_run_id, organization_id=task_v2.organization_id
            )
            entry = next(
                (
                    c
                    for c in ((run.failure_category or []) if run else [])
                    if isinstance(c, dict) and c.get("reason_code") == HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE
                ),
                None,
            )
            if entry is not None and run is not None and run.finished_at == owner.finished_at:
                await app.DATABASE.observer.set_final_failure_diagnostic(
                    task_v2.observer_cruise_id, task_v2.organization_id, owner.workflow_run_id, entry, owner.finished_at
                )
        task_v2 = (
            await app.DATABASE.observer.get_task_v2(task_v2.observer_cruise_id, organization_id=task_v2.organization_id)
            or task_v2
        )
    except Exception:
        LOG.warning("Failed to mirror the final diagnostic onto the task v2", exc_info=True)
    return task_v2


def _resolve_max_iterations(max_iterations_override: str | int | None) -> int:
    """Resolve the planner-iteration budget, never below the historical floor.

    The planner always ran DEFAULT_MAX_ITERATIONS regardless of the block field, so workflows
    persisted with the old (smaller) default must not regress — floor every value at it.
    """
    if max_iterations_override:
        try:
            return max(int(max_iterations_override), DEFAULT_MAX_ITERATIONS)
        except (ValueError, TypeError):
            LOG.info(
                "max_iterations_override isn't an integer, won't override",
                max_iterations_override=max_iterations_override,
            )
    return DEFAULT_MAX_ITERATIONS


def _converge_iterations_remaining(i: int, max_iterations: int, converge_pct: int) -> int | None:
    """Iterations left (including the current one) once inside the final converge_pct% window, else None.

    Returns >=1 inside the window so the planner can interpolate urgency; never 0. 0 pct disables.
    """
    if converge_pct <= 0:
        return None
    remaining = max_iterations - i
    window = max(1, (max_iterations * converge_pct) // 100)
    return remaining if remaining <= window else None


def _should_run_post_block_completion_check(
    block_success: bool | None,
    task_type: str,
    *,
    navigate_completion_check_enabled: bool,
    skip_completion_check_after_navigate: bool,
) -> bool:
    if block_success is not True:
        return False
    if skip_completion_check_after_navigate and task_type == "navigate" and navigate_completion_check_enabled:
        return False
    return True


async def settle_child_of_ended_parent(
    task_v2: TaskV2, parent_workflow_run_id: str | None, organization_id: str
) -> TaskV2 | None:
    """The child's own rows, settled as canceled, when its parent run ended or lost its lease before the child
    started; None when the child may proceed."""
    if not parent_workflow_run_id:
        return None
    parent = await app.DATABASE.workflow_runs.get_workflow_run(parent_workflow_run_id, organization_id=organization_id)
    if parent is not None and not parent.status.is_final() and not await run_lease_lost(parent_workflow_run_id):
        return None
    if task_v2.workflow_run_id:
        # The workflow service runs the terminal bookkeeping (runs list, duration, terminal hooks) a direct write skips.
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled_if_not_final(
            task_v2.workflow_run_id, failure_reason="The parent run ended before this task v2 started"
        )
    # Only the writer that ends the task sends its callback.
    won = await app.DATABASE.observer.update_task_v2_status_if_not_final(
        task_v2_id=task_v2.observer_cruise_id, organization_id=organization_id, status=TaskV2Status.canceled
    )
    settled = await app.DATABASE.observer.get_task_v2(task_v2.observer_cruise_id, organization_id=organization_id)
    settled = settled or task_v2
    if won:
        with browser_session_artifact_system_read():
            await send_task_v2_webhook(settled)
    return settled


async def run_task_v2_helper(
    organization: Organization,
    task_v2: TaskV2,
    request_id: str | None = None,
    max_steps_override: str | int | None = None,
    max_iterations_override: str | int | None = None,
    browser_session_id: str | None = None,
) -> tuple[Workflow, WorkflowRun, TaskV2] | tuple[None, None, TaskV2]:
    organization_id = organization.organization_id
    task_v2_id = task_v2.observer_cruise_id
    if task_v2.status != TaskV2Status.queued:
        LOG.error(
            "Task v2 is not queued. Duplicate task v2",
            task_v2_id=task_v2_id,
            status=task_v2.status,
            organization_id=organization_id,
        )
        return None, None, task_v2
    if not task_v2.prompt:
        LOG.error(
            "Task v2 url or prompt not found",
            task_v2_id=task_v2_id,
            organization_id=organization_id,
            prompt=task_v2.prompt,
            url=task_v2.url,
        )
        failure_reason = ""
        if not task_v2.prompt:
            failure_reason = "Task prompt is missing"
        elif not task_v2.url:
            failure_reason = "Task url is missing"
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id=task_v2_id,
            workflow_run_id=task_v2.workflow_run_id,
            failure_reason=failure_reason,
            organization_id=organization_id,
        )
        return None, None, task_v2
    if not task_v2.workflow_run_id:
        LOG.error(
            "Workflow run id not found in task v2",
            task_v2_id=task_v2_id,
            organization_id=organization_id,
        )
        return None, None, task_v2

    int_max_steps_override = None
    if max_steps_override:
        try:
            int_max_steps_override = int(max_steps_override)
            LOG.info("max_steps_override is set", max_steps=int_max_steps_override)
        except ValueError:
            LOG.info(
                "max_steps_override isn't an integer, won't override",
                max_steps_override=max_steps_override,
            )

    workflow_run_id = task_v2.workflow_run_id
    if not workflow_run_id:
        raise ValueError("workflow_run_id is missing")

    workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(workflow_run_id, organization_id=organization_id)
    if not workflow_run:
        LOG.error("Workflow run not found", workflow_run_id=workflow_run_id)
        return None, None, task_v2
    else:
        LOG.info("Workflow run found", workflow_run_id=workflow_run_id)

    # Marked backing rows stay outside the legacy created/queued repair scan until their strict worker begins. Admit
    # only the untouched reservation owned by this same TaskV2; an already-started running row remains a duplicate.
    strict_dispatch_reservation = (
        workflow_run.status == WorkflowRunStatus.running
        and workflow_run.started_at is None
        and task_v2.otp_request_id is not None
        and workflow_run.otp_request_id == task_v2.otp_request_id
    )
    if workflow_run.status != WorkflowRunStatus.queued and not strict_dispatch_reservation:
        LOG.warning("Duplicate workflow run execution", workflow_run_id=workflow_run_id, status=workflow_run.status)
        return None, None, task_v2

    workflow_id = workflow_run.workflow_id
    workflow = await app.WORKFLOW_SERVICE.get_workflow(workflow_id, organization_id=organization_id)
    if not workflow:
        LOG.error("Workflow not found", workflow_id=workflow_id)
        return None, None, task_v2

    ###################### run task v2 ######################

    # NOTE: run_task_v2 pushes a partial SkyvernContext via scoped() before
    # calling this function. We enrich it here with workflow-level fields
    # that are only available after the DB lookups above. This function
    # MUST be called inside run_task_v2's scoped() block.
    context = skyvern_context.ensure_context()
    current_run_id = context.run_id if context and context.run_id else task_v2_id
    # task v2 can be nested inside a workflow run, so we need to use the root workflow run id
    root_workflow_run_id = context.root_workflow_run_id if context and context.root_workflow_run_id else workflow_run_id
    context.organization_id = organization_id
    context.workflow_id = workflow_id
    context.workflow_permanent_id = workflow.workflow_permanent_id
    context.workflow_run_id = workflow_run_id
    context.root_workflow_run_id = root_workflow_run_id
    context.request_id = request_id
    context.task_v2_id = task_v2_id
    context.run_id = current_run_id
    context.browser_session_id = browser_session_id
    context.max_screenshot_scrolls = task_v2.max_screenshot_scrolls

    if await run_lease_lost(workflow_run_id):
        current = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
        return None, None, current or task_v2
    # The lease check above can be stale by the time these writes land: another server may have finished the run.
    task_v2 = await app.DATABASE.observer.update_task_v2(
        task_v2_id=task_v2_id, organization_id=organization_id, status=TaskV2Status.running, keep_final_status=True
    )
    if task_v2.status.is_final():
        return None, None, task_v2
    workflow = await app.WORKFLOW_SERVICE.get_workflow(workflow_id=workflow_run.workflow_id)
    workflow_run = await app.WORKFLOW_SERVICE.mark_workflow_run_as_running(
        workflow_run_id=workflow_run.workflow_run_id,
        workflow_definition_sha256=workflow_definition_sha256(workflow.workflow_definition),
    )
    if workflow_run.status.is_final():
        # Only the writer that ends the task sends its callback; a task finalizer that won first already sent one.
        won = await app.DATABASE.observer.update_task_v2_status_if_not_final(
            task_v2_id=task_v2_id,
            organization_id=organization_id,
            status=TaskV2Status(workflow_run.status.value),
        )
        task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id) or task_v2
        if won:
            await send_task_v2_webhook(task_v2)
        return None, None, task_v2
    await _set_up_workflow_context(workflow, workflow_run_id, organization, workflow_run.parent_workflow_run_id)
    # The startup awaits above give the parent time to end; the child must not reach a browser after that.
    settled = await settle_child_of_ended_parent(task_v2, workflow_run.parent_workflow_run_id, organization_id)
    if settled is not None:
        app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context(workflow_run_id)
        return None, None, settled

    user_prompt = task_v2.prompt
    task_history: list[dict] = []
    yaml_blocks: list[BLOCK_YAML_TYPES] = []
    yaml_parameters: list[PARAMETER_YAML_TYPES] = []
    current_url: str | None = None

    if browser_session_id:
        # Task V2 bypasses WorkflowService's normal browser-session acquisition path. Establish
        # the same immutable workflow lease here before the public BrowserManager call so the
        # worker can prove ownership without recomputing it later from mutable task/context data.
        lease_generation_id = await app.PERSISTENT_SESSIONS_MANAGER.begin_session(
            browser_session_id=browser_session_id,
            runnable_type="workflow_run",
            runnable_id=root_workflow_run_id,
            organization_id=organization_id,
        )
        context.browser_session_runnable_id = root_workflow_run_id
        context.browser_session_runnable_generation_id = lease_generation_id
        # The session belongs to the root run, so a refusal here leaves it as it is.
        settled = await settle_child_of_ended_parent(task_v2, workflow_run.parent_workflow_run_id, organization_id)
        if settled is not None:
            app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context(workflow_run_id)
            return None, None, settled

    browser_state = await app.BROWSER_MANAGER.get_or_create_for_workflow_run(
        workflow_run=workflow_run,
        url=str(task_v2.url) if task_v2.url else None,
        browser_session_id=browser_session_id,
        browser_profile_id=workflow_run.browser_profile_id,
        navigate=False,
        browser_session_runnable_id=root_workflow_run_id if browser_session_id else None,
        browser_session_runnable_generation_id=(
            context.browser_session_runnable_generation_id if browser_session_id else None
        ),
    )

    page = await browser_state.get_working_page()
    if page:
        current_url = await SkyvernFrame.get_url(page)

    task_v2 = await initialize_task_v2_metadata(
        task_v2=task_v2,
        workflow=workflow,
        workflow_run=workflow_run,
        organization=organization,
        user_prompt=task_v2.prompt,
        current_browser_url=current_url,
        user_url=task_v2.url,
    )
    url = str(task_v2.url)

    max_steps = int_max_steps_override or settings.MAX_STEPS_PER_TASK_V2
    max_iterations = _resolve_max_iterations(max_iterations_override)

    # Only advertise the compute task type to the planner when CodeBlock execution is available
    # for this org; otherwise the planner would emit compute steps that fail at execution.
    compute_enabled = await app.AGENT_FUNCTION.has_code_block_access(organization_id)
    # the planner's prior-iteration required_subgoals leg-checklist, carried forward when enabled
    prior_required_subgoals: list[dict] | None = None
    complete_criterion: str | None = None

    # When TaskV2 is inside a loop, each loop iteration should get fresh attempts
    # This is managed at the ForLoop level by calling run_task_v2 for each iteration
    # The max_iterations limit applies to this single TaskV2 execution
    for i in range(max_iterations):
        # validate the task execution
        await app.AGENT_FUNCTION.validate_task_execution(
            organization_id=organization_id,
            task_id=task_v2_id,
            task_version="v2",
        )

        # check the status of the workflow run
        workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(workflow_run_id, organization_id=organization_id)
        if not workflow_run:
            LOG.error("Workflow run not found", workflow_run_id=workflow_run_id)
            break

        if workflow_run.status == WorkflowRunStatus.canceled:
            LOG.info(
                "Task v2 is canceled. Stopping task v2",
                workflow_run_id=workflow_run_id,
                task_v2_id=task_v2_id,
            )
            task_v2 = await mark_task_v2_as_canceled(
                task_v2_id=task_v2_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
            )
            return workflow, workflow_run, task_v2

        LOG.info(f"Task v2 iteration i={i}", workflow_run_id=workflow_run_id, url=url)
        task_history_record: dict[str, Any] = {}
        context = skyvern_context.ensure_context()

        # Always ensure browser_state is available at the start of the loop
        fallback_url = settings.TASK_BLOCKED_SITE_FALLBACK_URL
        browser_state = await app.BROWSER_MANAGER.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            browser_session_id=browser_session_id,
            browser_profile_id=workflow_run.browser_profile_id,
        )
        page = await browser_state.get_working_page()
        should_fallback = False
        # if page is None:
        #     page = await browser_state.get_or_create_page(
        #         url=url,
        #         proxy_location=workflow_run.proxy_location,
        #         task_id=task_v2.task_id,
        #         workflow_run_id=workflow_run_id,
        #         script_id=task_v2.script_id,
        #         organization_id=organization_id,
        #         extra_http_headers=task_v2.extra_http_headers,
        #         browser_profile_id=workflow_run.browser_profile_id,
        #     )
        if page:
            current_url = await SkyvernFrame.get_url(page)
            page_loaded = False
            try:
                # Check if the page has a body element to verify it loaded
                # page will always be None if browser state failed to load
                page_loaded = await browser_state.validate_browser_context(page)
            except Exception:
                page_loaded = False
                LOG.warning(
                    "Page failed to load properly, fallback to Google",
                    exc_info=True,
                    url=url,
                    current_url=current_url,
                )

            if not page_loaded:
                # Page failed to load properly, fallback to Google
                if page:
                    try:
                        browser_state.begin_navigation()
                        await page.goto(fallback_url, timeout=settings.BROWSER_LOADING_TIMEOUT_MS)
                        await browser_state.record_navigation_result(None, url=fallback_url)
                        should_fallback = True
                    except Exception as navigation_error:
                        await browser_state.record_navigation_result(navigation_error)
                        LOG.exception("Failed to load Google fallback", exc_info=True, url=url, current_url=current_url)

        skip_completion_check_after_navigate_enabled = await planner_levers.skip_completion_check_after_navigate(
            organization_id
        )

        if i == 0 and current_url != url:
            if should_fallback:
                plan = f"Go to Google because the intended website ({url}) failed to load properly."
                task_type = "goto_url"
                task_history_record = {"type": task_type, "task": plan}
                block, block_yaml_list, parameter_yaml_list = await _generate_goto_url_task(
                    workflow_id=workflow_id,
                    url=fallback_url,
                )
            else:
                # Page loaded successfully, proceed with original URL
                plan = f"Go to this website: {url}"
                task_type = "goto_url"
                task_history_record = {"type": task_type, "task": plan}
                block, block_yaml_list, parameter_yaml_list = await _generate_goto_url_task(
                    workflow_id=workflow_id,
                    url=url,
                )
        else:
            try:
                scraped_page = await browser_state.scrape_website(
                    url=url,
                    cleanup_element_tree=app.AGENT_FUNCTION.cleanup_element_tree_factory(
                        engine_selection=browser_state.engine_selection
                    ),
                    scrape_exclude=app.scrape_exclude,
                )
                if page is None:
                    page = await browser_state.get_working_page()
            except ScreenshotTargetClosed:
                LOG.warning("Skipping task v2 iteration because the browser target closed", iteration=i, url=url)
                continue
            except Exception:
                LOG.exception(
                    "Failed to get browser state or scrape website in task v2 iteration", iteration=i, url=url
                )
                continue
            current_url = current_url if current_url else str(await SkyvernFrame.get_url(frame=page) if page else url)

            iterations_remaining = _converge_iterations_remaining(
                i, max_iterations, await planner_levers.converge_pct(organization_id)
            )
            try:
                open_tabs_context = await build_open_tabs_context(browser_state, page)
            except Exception:
                LOG.warning("Failed to build open-tabs context for the planner", exc_info=True)
                open_tabs_context = None
            planner_mini_goal_improvements = await _is_planner_mini_goal_improvements_enabled(organization_id)
            carry_subgoals_enabled = await planner_levers.carry_subgoals(organization_id)
            task_v2_prompt = load_prompt_with_elements(
                scraped_page,
                prompt_engine,
                "task_v2",
                current_url=current_url,
                user_goal=user_prompt,
                task_history=task_history,
                open_tabs_context=open_tabs_context,
                local_datetime=datetime.now(context.tz_info).isoformat(),
                compute_enabled=compute_enabled,
                prior_required_subgoals=prior_required_subgoals if carry_subgoals_enabled else None,
                iterations_remaining=iterations_remaining,
                step_budget=organization.max_steps_per_run or settings.MAX_STEPS_PER_RUN,
                planner_mini_goal_improvements=planner_mini_goal_improvements,
            )
            thought = await app.DATABASE.observer.create_thought(
                task_v2_id=task_v2_id,
                organization_id=organization_id,
                workflow_run_id=workflow_run.workflow_run_id,
                workflow_id=workflow.workflow_id,
                workflow_permanent_id=workflow.workflow_permanent_id,
                thought_type=ThoughtType.plan,
                thought_scenario=ThoughtScenario.generate_plan,
            )
            llm_api_handler = _get_task_v2_llm_api_handler(task_v2)
            task_v2_response = await llm_api_handler(
                prompt=task_v2_prompt,
                screenshots=scraped_page.screenshots,
                thought=thought,
                prompt_name="task_v2",
                system_prompt=task_v2.workflow_system_prompt,
            )
            LOG.info(
                "Task v2 response",
                **llm_response_log_metadata(task_v2_response),
                iteration=i,
                current_url=current_url,
                workflow_run_id=workflow_run_id,
            )
            # see if the user goal has achieved or not
            user_goal_achieved = task_v2_response.get("user_goal_achieved", False)
            should_terminate = task_v2_response.get("should_terminate", False)
            termination_reason = task_v2_response.get("termination_reason")
            failure_categories = bounded_failure_categories(task_v2_response.get("failure_categories"))
            observation = task_v2_response.get("page_info", "")
            thoughts: str = task_v2_response.get("thoughts", "")
            plan = task_v2_response.get("plan", "")
            task_type = task_v2_response.get("task_type", "")
            complete_criterion = (
                (task_v2_response.get("complete_criterion") or None) if planner_mini_goal_improvements else None
            )
            complete_criterion_is_untrusted = bool(complete_criterion)
            if carry_subgoals_enabled:
                _subgoals = task_v2_response.get("required_subgoals")
                if _subgoals:
                    prior_required_subgoals = _subgoals
            # Create and save task thought
            await app.DATABASE.observer.update_thought(
                thought_id=thought.observer_thought_id,
                organization_id=organization_id,
                thought=thoughts,
                observation=observation,
                answer=plan,
                output={
                    "task_type": task_type,
                    "user_goal_achieved": user_goal_achieved,
                    "should_terminate": should_terminate,
                    "termination_reason": termination_reason,
                },
            )

            if user_goal_achieved is True:
                LOG.info(
                    "User goal achieved. Workflow run will complete. Task v2 is stopping",
                    iteration=i,
                    workflow_run_id=workflow_run_id,
                )
                lost_task_v2 = await _fail_task_v2_after_browser_loss(task_v2_id, workflow_run_id, organization_id)
                if lost_task_v2 is not None:
                    task_v2 = lost_task_v2
                    break
                await _persist_completion_tab_screenshots(browser_state=browser_state, thought=thought)
                task_v2 = await _summarize_task_v2(
                    task_v2=task_v2,
                    task_history=task_history,
                    context=context,
                    screenshots=scraped_page.screenshots,
                )
                break

            if should_terminate is True:
                task_v2 = await _handle_task_v2_termination(
                    task_v2_id=task_v2_id,
                    organization_id=organization_id,
                    workflow_run_id=workflow_run_id,
                    workflow_id=workflow_id,
                    workflow_permanent_id=workflow.workflow_permanent_id,
                    termination_reason=termination_reason,
                    iteration=i,
                    failure_category=failure_categories,
                )
                return workflow, workflow_run, task_v2

            if not plan:
                LOG.warning("No plan found in task v2 response", **llm_response_log_metadata(task_v2_response))
                continue

            # parse task v2 response and run the next task
            if not task_type:
                LOG.error("No task type found in task v2 response", **llm_response_log_metadata(task_v2_response))
                task_v2 = await mark_task_v2_as_failed(
                    task_v2_id=task_v2_id,
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                    failure_reason="Skyvern failed to generate a task. Please try again later.",
                )
                break

            if task_type == "extract":
                try:
                    block, block_yaml_list, parameter_yaml_list = await _generate_extraction_task(
                        task_v2=task_v2,
                        workflow_id=workflow_id,
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        workflow_run_id=workflow_run_id,
                        current_url=current_url,
                        scraped_page=scraped_page,
                        data_extraction_goal=plan,
                        task_history=task_history,
                    )
                    task_history_record = {"type": task_type, "task": plan}
                except Exception:
                    LOG.exception("Failed to generate extraction task")
                    task_v2 = await mark_task_v2_as_failed(
                        task_v2_id=task_v2_id,
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                        failure_reason="Failed to generate the extraction task.",
                    )
                    break
            elif task_type == "navigate":
                original_url = url if i == 0 else None
                navigation_goal = MINI_GOAL_TEMPLATE.format(main_goal=user_prompt, mini_goal=plan)
                block, block_yaml_list, parameter_yaml_list = await _generate_navigation_task(
                    workflow_id=workflow_id,
                    workflow_permanent_id=workflow.workflow_permanent_id,
                    workflow_run_id=workflow_run_id,
                    original_url=original_url,
                    navigation_goal=navigation_goal,
                    totp_verification_url=task_v2.totp_verification_url,
                    totp_identifier=task_v2.totp_identifier,
                    complete_criterion=complete_criterion,
                    complete_criterion_is_untrusted=complete_criterion_is_untrusted,
                )
                task_history_record = {"type": task_type, "task": plan}
            elif task_type == "loop":
                try:
                    block, block_yaml_list, parameter_yaml_list, extraction_obj, inner_task = await _generate_loop_task(
                        task_v2=task_v2,
                        workflow_id=workflow_id,
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        workflow_run_id=workflow_run_id,
                        plan=plan,
                        browser_state=browser_state,
                        original_url=url,
                        scraped_page=scraped_page,
                        planner_mini_goal_improvements=planner_mini_goal_improvements,
                    )
                    task_history_record = {
                        "type": task_type,
                        "task": plan,
                        "loop_over_values": extraction_obj.get("loop_values"),
                        "task_inside_the_loop": inner_task,
                    }
                except Exception:
                    LOG.exception("Failed to generate loop task")
                    task_v2 = await mark_task_v2_as_failed(
                        task_v2_id=task_v2_id,
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                        failure_reason="Failed to generate the loop.",
                    )
                    break
            elif task_type == "compute":
                try:
                    block, block_yaml_list, parameter_yaml_list = await _generate_compute_task(
                        task_v2=task_v2,
                        workflow_id=workflow_id,
                        plan=plan,
                        task_history=task_history,
                    )
                    task_history_record = {"type": task_type, "task": plan}
                except Exception:
                    LOG.exception("Failed to generate compute task")
                    task_v2 = await mark_task_v2_as_failed(
                        task_v2_id=task_v2_id,
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                        failure_reason="Failed to generate the compute task.",
                    )
                    break
            else:
                LOG.info("Unsupported task type", task_type=task_type)
                task_v2 = await mark_task_v2_as_failed(
                    task_v2_id=task_v2_id,
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                    failure_reason=f"Unsupported task block type gets generated: {task_type}",
                )
                break
        # refresh workflow
        yaml_blocks.extend(block_yaml_list)
        yaml_parameters.extend(parameter_yaml_list)

        # The definition holds the plan and the data read so far, so only a workflow that the customer asked to
        # keep is saved for an organization without recordings.
        if workflow.status == WorkflowStatus.published or app.AGENT_FUNCTION.may_record_runs(organization_id):
            # Update workflow definition
            workflow_definition_yaml = WorkflowDefinitionYAML(
                parameters=yaml_parameters,
                blocks=yaml_blocks,
            )
            workflow_create_request = WorkflowCreateYAMLRequest(
                title=workflow.title,
                description=workflow.description,
                proxy_location=runtime_proxy_location(task_v2.proxy_location),
                workflow_definition=workflow_definition_yaml,
                status=workflow.status,
                max_screenshot_scrolls=task_v2.max_screenshot_scrolls,
                extra_http_headers=workflow.extra_http_headers or {},
                cdp_connect_headers=workflow.cdp_connect_headers or {},
            )
            LOG.info("Creating workflow from request", workflow_permanent_id=workflow.workflow_permanent_id)
            workflow = await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=organization,
                request=workflow_create_request,
                workflow_permanent_id=workflow.workflow_permanent_id,
                delete_script=False,
                build_source=WorkflowBuildSource.internal,
            )
            LOG.info("Workflow created", workflow_id=workflow.workflow_id)

        # generate the extraction task
        block_result = await block.execute_safe(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        task_history_record["status"] = str(block_result.status)
        if block_result.failure_reason:
            task_history_record["reason"] = block_result.failure_reason

        extracted_data = _get_extracted_data_from_block_result(
            block_result,
            task_type,
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
        )
        # Fallback for navigate: recover from the COMPLETE action only when extraction was
        # expected but came back null (extracted_information present and None). A navigate
        # block's output is always a TaskOutput dump, so the key is always present here.
        block_output = block_result.output_parameter_value
        if (
            extracted_data is None
            and task_type == "navigate"
            and block_result.success
            and isinstance(block_output, dict)
            and "extracted_information" in block_output
            and block_output["extracted_information"] is None
        ):
            extracted_data = await _get_navigate_complete_output(
                block_result,
                organization_id,
                task_v2_id=task_v2_id,
                workflow_run_id=workflow_run_id,
            )
            if extracted_data is not None:
                LOG.info(
                    "Recovered navigate terminal output from COMPLETE action",
                    task_v2_id=task_v2_id,
                    workflow_run_id=workflow_run_id,
                )
        if extracted_data is not None:
            task_history_record["extracted_data"] = extracted_data
        # A block's output has the real password, and a compute step saves this history in the workflow's definition.
        task_history.append(skyvern_context.redact_new_account_passwords(task_history_record))
        # execute the extraction task
        workflow_run = await handle_block_result(
            task_v2_id,
            block,
            block_result,
            workflow,
            workflow_run,
            browser_session_id=browser_session_id,
        )
        if workflow_run.status != WorkflowRunStatus.running:
            LOG.info(
                "Workflow run is not running anymore, stopping the task v2",
                workflow_run_id=workflow_run_id,
                status=workflow_run.status,
            )
            task_v2 = await update_task_v2_status_to_workflow_run_status(
                task_v2_id=task_v2_id,
                workflow_run_status=workflow_run.status,
                organization_id=organization_id,
            )
            break
        if _should_run_post_block_completion_check(
            block_result.success,
            task_type,
            navigate_completion_check_enabled=bool(complete_criterion),
            skip_completion_check_after_navigate=skip_completion_check_after_navigate_enabled,
        ):
            completion_screenshots: list[bytes] = []
            completion_scraped_page: ScrapedPage | None = None
            completion_open_tabs_context: str | None = None
            try:
                browser_state = await app.BROWSER_MANAGER.get_or_create_for_workflow_run(
                    workflow_run=workflow_run,
                    url=url,
                    browser_session_id=browser_session_id,
                    browser_profile_id=workflow_run.browser_profile_id,
                )
                completion_scraped_page = await browser_state.scrape_website(
                    url=url,
                    cleanup_element_tree=app.AGENT_FUNCTION.cleanup_element_tree_factory(
                        engine_selection=browser_state.engine_selection
                    ),
                    scrape_exclude=app.scrape_exclude,
                )
                completion_screenshots = completion_scraped_page.screenshots
            except Exception:
                LOG.warning("Failed to scrape the website for task v2 completion check", exc_info=True)
            if completion_scraped_page is not None:
                try:
                    completion_open_tabs_context = await build_open_tabs_context(
                        browser_state, await browser_state.get_working_page()
                    )
                except Exception:
                    LOG.warning("Failed to build open-tabs context for completion check", exc_info=True)
            lost_task_v2 = await _fail_task_v2_after_browser_loss(
                task_v2_id, workflow_run_id, organization_id, completed_block=(block, block_result)
            )
            if lost_task_v2 is not None:
                task_v2 = lost_task_v2
                break

            task_v2_completion_prompt = prompt_engine.load_prompt(
                "task_v2_check_completion",
                user_goal=user_prompt,
                task_history=task_history,
                open_tabs_context=completion_open_tabs_context,
                local_datetime=datetime.now(context.tz_info).isoformat(),
            )
            thought = await app.DATABASE.observer.create_thought(
                task_v2_id=task_v2_id,
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                workflow_id=workflow_id,
                workflow_permanent_id=workflow.workflow_permanent_id,
                thought_type=ThoughtType.user_goal_check,
                thought_scenario=ThoughtScenario.user_goal_check,
            )
            completion_resp = await _get_task_v2_llm_api_handler(task_v2)(
                prompt=task_v2_completion_prompt,
                screenshots=completion_screenshots,
                thought=thought,
                prompt_name="task_v2_check_completion",
                system_prompt=task_v2.workflow_system_prompt,
            )
            LOG.info(
                "Task v2 completion check response",
                **llm_response_log_metadata(completion_resp),
                iteration=i,
                workflow_run_id=workflow_run_id,
                task_history_count=len(task_history),
            )
            user_goal_achieved = completion_resp.get("user_goal_achieved", False)
            should_terminate = completion_resp.get("should_terminate", False)
            termination_reason = completion_resp.get("termination_reason")
            completion_failure_categories = bounded_failure_categories(completion_resp.get("failure_categories"))
            thought_content = completion_resp.get("thoughts", "")
            await app.DATABASE.observer.update_thought(
                thought_id=thought.observer_thought_id,
                organization_id=organization_id,
                thought=thought_content,
                output={
                    "user_goal_achieved": user_goal_achieved,
                    "should_terminate": should_terminate,
                    "termination_reason": termination_reason,
                },
            )
            if user_goal_achieved:
                LOG.info(
                    "User goal achieved according to the task v2 completion check",
                    iteration=i,
                    workflow_run_id=workflow_run_id,
                    **llm_response_log_metadata(completion_resp),
                )
                lost_task_v2 = await _fail_task_v2_after_browser_loss(
                    task_v2_id, workflow_run_id, organization_id, completed_block=(block, block_result)
                )
                if lost_task_v2 is not None:
                    task_v2 = lost_task_v2
                    break
                await _persist_completion_tab_screenshots(browser_state=browser_state, thought=thought)
                task_v2 = await _summarize_task_v2(
                    task_v2=task_v2,
                    task_history=task_history,
                    context=context,
                    screenshots=completion_screenshots,
                    completed_block=(block, block_result),
                )
                break

            if should_terminate:
                task_v2 = await _handle_task_v2_termination(
                    task_v2_id=task_v2_id,
                    organization_id=organization_id,
                    workflow_run_id=workflow_run_id,
                    workflow_id=workflow_id,
                    workflow_permanent_id=workflow.workflow_permanent_id,
                    termination_reason=termination_reason,
                    iteration=i,
                    source="completion_check",
                    failure_category=completion_failure_categories,
                )
                return workflow, workflow_run, task_v2

        # total step number validation
        workflow_run_tasks = await app.DATABASE.tasks.get_tasks_by_workflow_run_id(workflow_run_id=workflow_run_id)
        total_step_count = await app.DATABASE.tasks.get_total_unique_step_order_count_by_task_ids(
            task_ids=[task.task_id for task in workflow_run_tasks],
            organization_id=organization_id,
        )
        if total_step_count >= max_steps:
            LOG.info("Task v2 failed - run out of steps", max_steps=max_steps, workflow_run_id=workflow_run_id)
            failure_reason, llm_failure_categories, root_user_errors = await _summarize_max_steps_failure_reason(
                task_v2, organization_id, browser_state, task_history
            )
            full_failure_reason = (
                f"Reached the max number of {max_steps} steps."
                f" Possible failure reasons: {failure_reason}"
                f' If you need more steps, update the "Max Steps Override"'
                f" configuration when running the task. Or add/update the"
                f' "x-max-steps-override" header with your desired number'
                f" of steps in the API request."
            )
            failure_category = llm_failure_categories or app.AGENT_FUNCTION.classify_failure(
                full_failure_reason, fallback_to_unknown=True, status=TaskV2Status.failed
            )
            LOG.info(
                "Task failure classified",
                task_v2_id=task_v2_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                task_status="failed",
                failure_category=failure_category,
                primary_failure_category=failure_category[0].get("category") if failure_category else None,
                failure_category_source="llm" if llm_failure_categories else "code_level",
                failure_category_path="v2_max_steps",
            )
            summary_description, summarized_output = await _best_effort_failure_deliverable(
                task_v2, task_history, context
            )
            task_v2 = await mark_task_v2_as_failed(
                task_v2_id=task_v2_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                failure_reason=full_failure_reason,
                # An output-only entry after the primary: readers of the primary or the category set are unchanged.
                failure_category=with_root_user_errors(
                    failure_category, [error.model_dump(mode="json") for error in root_user_errors]
                ),
                summary=summary_description,
                output=summarized_output,
            )
            return workflow, workflow_run, task_v2
    else:
        # Loop completed without early exit - task exceeded max iterations
        max_iterations_failure_reason = f"Task exceeded maximum of {max_iterations} planning iterations. Consider simplifying the task or breaking it into smaller steps."
        max_iterations_failure_category = app.AGENT_FUNCTION.classify_failure(
            max_iterations_failure_reason, fallback_to_unknown=True, status=TaskV2Status.failed
        )
        LOG.info(
            "Task v2 failed - exceeded maximum iterations",
            max_iterations=max_iterations,
            workflow_run_id=workflow_run_id,
        )
        LOG.info(
            "Task failure classified",
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            task_status="failed",
            failure_category=max_iterations_failure_category,
            primary_failure_category=max_iterations_failure_category[0].get("category")
            if max_iterations_failure_category
            else None,
            failure_category_source="code_level",
            failure_category_path="v2_max_iterations",
        )
        summary_description, summarized_output = await _best_effort_failure_deliverable(task_v2, task_history, context)
        task_v2 = await mark_task_v2_as_failed(
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            failure_reason=max_iterations_failure_reason,
            failure_category=max_iterations_failure_category,
            summary=summary_description,
            output=summarized_output,
        )

    return workflow, workflow_run, task_v2


async def handle_block_result(
    task_v2_id: str,
    block: BlockTypeVar,
    block_result: BlockResult,
    workflow: Workflow,
    workflow_run: WorkflowRun,
    is_last_block: bool = True,
    browser_session_id: str | None = None,
) -> WorkflowRun:
    workflow_run_id = workflow_run.workflow_run_id
    if block_result.status == BlockStatus.canceled:
        LOG.info(
            "Block with type {block.block_type} was canceled for workflow run {workflow_run_id}, cancelling workflow run",
            block_type=block.block_type,
            workflow_run_id=workflow_run.workflow_run_id,
            block_status=block_result.status,
            block_type_var=block.block_type,
            block_label=block.label,
        )
        await mark_task_v2_as_canceled(
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            organization_id=workflow_run.organization_id,
        )

    elif block_result.status == BlockStatus.failed:
        # Run-level outcome, surfaced via the run's failure handling below; not a platform fault.
        LOG.warning(
            f"Block with type {block.block_type} failed for workflow run {workflow_run_id}",
            block_type=block.block_type,
            workflow_run_id=workflow_run.workflow_run_id,
            block_status=block_result.status,
            block_type_var=block.block_type,
            block_label=block.label,
        )
        if BROWSER_CONNECTION_LOST_ERROR_CODE in block_result.error_codes:
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
                workflow_run_id=workflow_run_id,
                failure_reason=block_result.failure_reason,
                _on_terminal_write=_hold_terminal_write(task_v2_id, workflow_run_id),
            )
            await _end_task_v2_after_browser_loss(task_v2_id, workflow_run_id, workflow_run.organization_id)
        elif block.continue_on_failure and not is_last_block:
            LOG.warning(
                f"Block with type {block.block_type} failed but will continue executing the workflow run {workflow_run_id}",
                block_type=block.block_type,
                workflow_run_id=workflow_run.workflow_run_id,
                block_status=block_result.status,
                continue_on_failure=block.continue_on_failure,
                block_type_var=block.block_type,
                block_label=block.label,
            )
        # task v2 will continue running the workflow
    elif block_result.status == BlockStatus.terminated:
        LOG.info(
            f"Block with type {block.block_type} was terminated for workflow run {workflow_run_id}",
            block_type=block.block_type,
            workflow_run_id=workflow_run.workflow_run_id,
            block_status=block_result.status,
            block_type_var=block.block_type,
            block_label=block.label,
        )
        if block.continue_on_failure and not is_last_block:
            LOG.warning(
                f"Block with type {block.block_type} was terminated for workflow run {workflow_run_id}, but will continue executing the workflow run",
                block_type=block.block_type,
                workflow_run_id=workflow_run.workflow_run_id,
                block_status=block_result.status,
                continue_on_failure=block.continue_on_failure,
                block_type_var=block.block_type,
                block_label=block.label,
            )
    # refresh workflow run model
    return await app.WORKFLOW_SERVICE.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=workflow_run.organization_id,
    )


async def _fail_task_v2_after_browser_loss(
    task_v2_id: str,
    workflow_run_id: str,
    organization_id: str,
    completed_block: tuple[BlockTypeVar, BlockResult] | None = None,
) -> TaskV2 | None:
    # A success observed after the run lost its browser natively cannot complete the task.
    if get_browser_connection_loss(app.BROWSER_MANAGER.get_for_workflow_run(workflow_run_id)) is None:
        return None
    LOG.warning("Browser connection lost: task v2 stops without a completion decision", workflow_run_id=workflow_run_id)
    failure_reason = get_user_facing_exception_message(MissingBrowserState(workflow_run_id=workflow_run_id))
    if completed_block is not None:
        block, block_result = completed_block
        await block.build_block_result(
            success=False,
            failure_reason=failure_reason,
            status=BlockStatus.failed,
            workflow_run_block_id=block_result.workflow_run_block_id,
            organization_id=organization_id,
            error_codes=list(dict.fromkeys([*block_result.error_codes, BROWSER_CONNECTION_LOST_ERROR_CODE])),
            can_continue_after_failure=False,
        )
    await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final(
        workflow_run_id=workflow_run_id,
        failure_reason=failure_reason,
        _on_terminal_write=_hold_terminal_write(task_v2_id, workflow_run_id),
    )
    return await _end_task_v2_after_browser_loss(task_v2_id, workflow_run_id, organization_id)


async def _end_task_v2_after_browser_loss(task_v2_id: str, workflow_run_id: str, organization_id: str) -> TaskV2:
    current = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
    if current is not None and current.status.is_final():
        # The writer that ended the task first, such as a cancellation, already sent its terminal callback.
        return current
    workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(
        workflow_run_id=workflow_run_id, organization_id=organization_id
    )
    won = False
    if workflow_run.status.is_final():
        won = await app.DATABASE.observer.update_task_v2_status_if_not_final(
            task_v2_id=task_v2_id,
            organization_id=organization_id,
            status=TaskV2Status(workflow_run.status),
        )
    task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
    if task_v2 is None:
        raise TaskV2NotFound(task_v2_id=task_v2_id)
    if won:
        await send_task_v2_webhook(task_v2)
    return task_v2


async def _set_up_workflow_context(
    workflow: Workflow, workflow_run_id: str, organization: Organization, parent_workflow_run_id: str | None = None
) -> None:
    """
    TODO: see if we could remove this function as we can just set an empty workflow context
    """
    # Get all <workflow parameter, workflow run parameter> tuples
    wp_wps_tuples = await app.WORKFLOW_SERVICE.get_workflow_run_parameter_tuples(workflow_run_id=workflow_run_id)
    workflow_output_parameters = await app.WORKFLOW_SERVICE.get_workflow_output_parameters(
        workflow_id=workflow.workflow_id
    )
    context = await app.WORKFLOW_CONTEXT_MANAGER.initialize_workflow_run_context(
        organization,
        workflow_run_id,
        workflow.title,
        workflow.workflow_id,
        workflow.workflow_permanent_id,
        wp_wps_tuples,
        workflow_output_parameters,
        [],
        [],
        None,
        workflow,
        mask_secrets=getattr(workflow, "mask_secrets", False),
        parent_workflow_run_id=parent_workflow_run_id,
    )
    # The generated workflow has no inputs to mark, so a block's inner run scrubs what its parent run scrubs.
    context.redacted_values |= app.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run(parent_workflow_run_id)
    # The block's prompt was rendered with the parent's placeholders for its secret inputs.
    if parent_workflow_run_id and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(parent_workflow_run_id):
        parent_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(parent_workflow_run_id)
        inherited = secret_input_placeholders(parent_context)
        for placeholder in inherited:
            context.secrets[placeholder] = parent_context.secrets[placeholder]
        context.inherited_secret_input_placeholders = inherited


async def _is_planner_mini_goal_improvements_enabled(organization_id: str) -> bool:
    """Resolve the org-gated flag for specific self-contained mini goals, per-block complete_criterion,
    and inline loop_values, falling back to the settings default when the provider is unavailable."""
    try:
        if await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
            "PLANNER_MINI_GOAL_IMPROVEMENTS", organization_id, properties={"organization_id": organization_id}
        ):
            return True
    except Exception:
        LOG.warning(
            "Failed to resolve PLANNER_MINI_GOAL_IMPROVEMENTS feature flag; using settings default", exc_info=True
        )
    return settings.PLANNER_MINI_GOAL_IMPROVEMENTS


async def _generate_loop_task(
    task_v2: TaskV2,
    workflow_id: str,
    workflow_permanent_id: str,
    workflow_run_id: str,
    plan: str,
    browser_state: BrowserState,
    original_url: str,
    scraped_page: ScrapedPage,
    planner_mini_goal_improvements: bool = False,
) -> tuple[ForLoopBlock, list[BLOCK_YAML_TYPES], list[PARAMETER_YAML_TYPES], dict[str, Any], dict[str, Any]]:
    for_loop_parameter_yaml_list: list[PARAMETER_YAML_TYPES] = []
    loop_value_extraction_goal = prompt_engine.load_prompt(
        "task_v2_loop_task_extraction_goal",
        plan=plan,
    )
    data_extraction_thought = f"Going to generate a list of values to go through based on the plan: {plan}."
    thought = await app.DATABASE.observer.create_thought(
        task_v2_id=task_v2.observer_cruise_id,
        organization_id=task_v2.organization_id,
        workflow_run_id=workflow_run_id,
        workflow_id=workflow_id,
        workflow_permanent_id=workflow_permanent_id,
        thought_type=ThoughtType.plan,
        thought_scenario=ThoughtScenario.extract_loop_values,
        thought=data_extraction_thought,
    )
    # generate screenshot artifact for the thought
    if scraped_page.screenshots:
        for screenshot in scraped_page.screenshots:
            await app.ARTIFACT_MANAGER.create_thought_artifact(
                thought=thought,
                artifact_type=ArtifactType.SCREENSHOT_LLM,
                data=screenshot,
            )
    loop_random_string = generate_random_string()
    label = f"extraction_task_for_loop_{loop_random_string}"
    loop_values_key = f"loop_values_{loop_random_string}"
    extraction_block_yaml = ExtractionBlockYAML(
        label=label,
        data_extraction_goal=loop_value_extraction_goal,
        data_schema=_generate_data_extraction_schema_for_loop(loop_values_key),
    )
    loop_value_extraction_output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=extraction_block_yaml,
    )
    extraction_block_for_loop = ExtractionBlock(
        label=label,
        data_extraction_goal=loop_value_extraction_goal,
        data_schema=_generate_data_extraction_schema_for_loop(loop_values_key),
        output_parameter=loop_value_extraction_output_parameter,
    )
    extraction_block_for_loop.mark_internal_evaluation()

    extraction_block_result = await extraction_block_for_loop.execute_safe(
        workflow_run_id=workflow_run_id,
        organization_id=task_v2.organization_id,
    )
    LOG.info(
        "Extraction block result",
        status=extraction_block_result.status,
        extraction_block_result=extraction_block_result,
    )
    if extraction_block_result.success is False:
        LOG.error(
            "Failed to execute the extraction block for the loop task",
            status=extraction_block_result.status,
            extraction_block_result=extraction_block_result,
        )
        raise Exception("extraction_block failed")
    try:
        output_value_obj = extraction_block_result.output_parameter_value.get("extracted_information")  # type: ignore
        if not output_value_obj or not isinstance(output_value_obj, dict):
            raise Exception("Invalid output parameter of the extraction block for the loop task")
        if loop_values_key not in output_value_obj:
            raise Exception("loop_values_key not found in the output parameter of the extraction block")
        if "is_loop_value_link" not in output_value_obj:
            raise Exception("is_loop_value_link not found in the output parameter of the extraction block")
        loop_values = output_value_obj.get(loop_values_key, [])
        is_loop_value_link = output_value_obj.get("is_loop_value_link")
    except Exception:
        LOG.error(
            "Failed to validate the output parameter of the extraction block for the loop task",
            status=extraction_block_result.status,
            extraction_block_result=extraction_block_result,
        )
        raise
    extraction_output_value = extraction_block_result.output_parameter_value

    # update the thought
    await app.DATABASE.observer.update_thought(
        thought_id=thought.observer_thought_id,
        organization_id=task_v2.organization_id,
        output=skyvern_context.redact_new_account_passwords(output_value_obj),
    )

    # create ContextParameter for the loop over pointer that ForLoopBlock needs.
    loop_for_context_parameter = ContextParameter(
        key=loop_values_key,
        source=loop_value_extraction_output_parameter,
    )
    for_loop_parameter_yaml_list.append(
        ContextParameterYAML(
            key=loop_for_context_parameter.key,
            description=loop_for_context_parameter.description,
            source_parameter_key=loop_value_extraction_output_parameter.key,
        )
    )
    app.WORKFLOW_CONTEXT_MANAGER.add_context_parameter(workflow_run_id, loop_for_context_parameter)
    await app.WORKFLOW_CONTEXT_MANAGER.set_parameter_values_for_output_parameter_dependent_blocks(
        workflow_run_id=workflow_run_id,
        output_parameter=loop_value_extraction_output_parameter,
        # The loop can open these values as links, and a link can be any site's.
        value=skyvern_context.redact_new_account_passwords(extraction_output_value),
    )
    url: str | None = None
    task_parameters: list[PARAMETER_TYPE] = []
    if is_loop_value_link is True:
        LOG.info("Loop values are links", loop_values=loop_values)
        context_parameter_key = url = f"task_in_loop_url_{loop_random_string}"
    else:
        LOG.info("Loop values are not links", loop_values=loop_values)
        url = None
        # Suffix with the per-loop random string so multiple non-link loop tasks in one run
        # don't all emit a parameter keyed "target", which fails duplicate-key validation.
        context_parameter_key = f"target_{loop_random_string}"

    # create ContextParameter for the value
    url_value_context_parameter = ContextParameter(
        key=context_parameter_key,
        source=loop_for_context_parameter,
    )
    task_parameters.append(url_value_context_parameter)
    for_loop_parameter_yaml_list.append(
        ContextParameterYAML(
            key=url_value_context_parameter.key,
            description=url_value_context_parameter.description,
            source_parameter_key=loop_for_context_parameter.key,
        )
    )
    app.WORKFLOW_CONTEXT_MANAGER.add_context_parameter(workflow_run_id, url_value_context_parameter)

    task_in_loop_label = f"task_in_loop_{generate_random_string()}"
    context = skyvern_context.ensure_context()
    task_in_loop_metadata_prompt = prompt_engine.load_prompt(
        "task_v2_generate_task_block",
        plan=plan,
        local_datetime=datetime.now(context.tz_info).isoformat(),
        is_link=is_loop_value_link,
        loop_values=loop_values,
        planner_mini_goal_improvements=planner_mini_goal_improvements,
    )
    thought_task_in_loop = await app.DATABASE.observer.create_thought(
        task_v2_id=task_v2.observer_cruise_id,
        organization_id=task_v2.organization_id,
        workflow_run_id=workflow_run_id,
        workflow_id=workflow_id,
        workflow_permanent_id=workflow_permanent_id,
        thought_type=ThoughtType.internal_plan,
        thought_scenario=ThoughtScenario.generate_task_in_loop,
    )
    task_in_loop_metadata_response = await _get_task_v2_llm_api_handler(task_v2)(
        task_in_loop_metadata_prompt,
        screenshots=scraped_page.screenshots,
        thought=thought_task_in_loop,
        prompt_name="task_v2_generate_task_block",
        system_prompt=task_v2.workflow_system_prompt,
    )
    LOG.info("Task in loop metadata response", **llm_response_log_metadata(task_in_loop_metadata_response))
    navigation_goal = task_in_loop_metadata_response.get("navigation_goal")
    data_extraction_goal = task_in_loop_metadata_response.get("data_extraction_goal")
    data_extraction_schema = task_in_loop_metadata_response.get("data_schema")
    thought_content = task_in_loop_metadata_response.get("thoughts")
    await app.DATABASE.observer.update_thought(
        thought_id=thought_task_in_loop.observer_thought_id,
        organization_id=task_v2.organization_id,
        thought=thought_content,
        output=task_in_loop_metadata_response,
    )
    if data_extraction_goal and navigation_goal:
        navigation_goal = (
            navigation_goal
            + " Optimize for extracting as much data as possible. Complete when most data is seen even if some data is partially missing."
        )
    block_yaml = TaskBlockYAML(
        label=task_in_loop_label,
        url=url,
        title=task_in_loop_label,
        navigation_goal=navigation_goal,
        data_extraction_goal=data_extraction_goal,
        data_schema=data_extraction_schema,
        parameter_keys=[param.key for param in task_parameters],
        continue_on_failure=True,
        complete_verification=False,
    )
    block_yaml_output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=block_yaml,
    )
    task_in_loop_block = TaskBlock(
        label=task_in_loop_label,
        url=url,
        title=task_in_loop_label,
        navigation_goal=navigation_goal,
        data_extraction_goal=data_extraction_goal,
        data_schema=data_extraction_schema,
        output_parameter=block_yaml_output_parameter,
        parameters=task_parameters,
        continue_on_failure=True,
        complete_verification=False,
    )

    # use the output parameter of the extraction block to create the for loop block
    for_loop_yaml = ForLoopBlockYAML(
        label=f"loop_{generate_random_string()}",
        loop_over_parameter_key=loop_for_context_parameter.key,
        loop_blocks=[block_yaml],
    )
    output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=for_loop_yaml,
    )
    return (
        ForLoopBlock(
            label=for_loop_yaml.label,
            # TODO: this loop over parameter needs to be a context parameter
            loop_over=loop_for_context_parameter,
            loop_blocks=[task_in_loop_block],
            output_parameter=output_parameter,
        ),
        [extraction_block_yaml, for_loop_yaml],
        for_loop_parameter_yaml_list,
        output_value_obj,
        {
            "inner_task_label": task_in_loop_block.label,
            "inner_task_navigation_goal": navigation_goal,
            "inner_task_data_extraction_goal": data_extraction_goal,
        },
    )


async def _generate_extraction_task(
    task_v2: TaskV2,
    workflow_id: str,
    workflow_permanent_id: str,
    workflow_run_id: str,
    current_url: str,
    scraped_page: ScrapedPage,
    data_extraction_goal: str,
    task_history: list[dict] | None = None,
) -> tuple[ExtractionBlock, list[BLOCK_YAML_TYPES], list[PARAMETER_YAML_TYPES]]:
    LOG.info("Generating extraction task", data_extraction_goal=data_extraction_goal, current_url=current_url)
    # extract the data
    context = skyvern_context.ensure_context()
    generate_extraction_task_prompt = load_prompt_with_elements(
        element_tree_builder=scraped_page,
        prompt_engine=prompt_engine,
        template_name="task_v2_generate_extraction_task",
        current_url=current_url,
        data_extraction_goal=data_extraction_goal,
        local_datetime=datetime.now(context.tz_info).isoformat(),
    )

    max_retries = 3
    last_exc: Exception | None = None
    generate_extraction_task_response: dict[str, Any] | None = None
    for attempt in range(max_retries):
        try:
            generate_extraction_task_response = await _get_task_v2_llm_api_handler(task_v2)(
                generate_extraction_task_prompt,
                task_v2=task_v2,
                prompt_name="task_v2_generate_extraction_task",
                organization_id=task_v2.organization_id,
                system_prompt=task_v2.workflow_system_prompt,
            )
            break
        except (InvalidLLMResponseFormat, EmptyLLMResponseError) as e:
            LOG.warning(
                "Empty or invalid LLM response during extraction task generation, retrying",
                attempt=attempt + 1,
                max_attempts=max_retries,
                error_type=type(e).__name__,
            )
            last_exc = e
    else:
        raise last_exc  # type: ignore[misc]

    assert generate_extraction_task_response is not None
    LOG.info("Data extraction response", **llm_response_log_metadata(generate_extraction_task_response))

    # create OutputParameter for the data_extraction block
    data_schema: dict[str, Any] | list | None = generate_extraction_task_response.get("schema")
    label = f"data_extraction_{generate_random_string()}"
    url: str | None = None
    if not task_history:
        # data extraction is the very first block
        url = current_url
    extraction_block_yaml = ExtractionBlockYAML(
        label=label,
        data_extraction_goal=data_extraction_goal,
        data_schema=data_schema,
        url=url,
    )
    output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=extraction_block_yaml,
    )
    # create ExtractionBlock
    return (
        ExtractionBlock(
            label=label,
            url=url,
            data_extraction_goal=data_extraction_goal,
            data_schema=data_schema,
            output_parameter=output_parameter,
        ),
        [extraction_block_yaml],
        [],
    )


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines)


class ComputeTaskError(Exception):
    """Raised when a compute task cannot be generated (e.g. no gathered data to compute over)."""


# Names the compute sandbox exposes (or builtins it must not reach) that data-only synthesis must
# never touch: the live browser page (SSRF/exfiltration), the OTP secret fetcher, async primitives,
# the regex engine (ReDoS), and dynamic-exec builtins. is_safe_code does not block these as bare
# names, so compute validates against this list separately.
_COMPUTE_FORBIDDEN_NAMES = frozenset({"page", "otp", "asyncio", "sleep", "re", "eval", "exec", "compile"})
# Attributes that defeat the no-dunder guarantee: str.format/format_map interpret dunders inside the
# format string at runtime (e.g. "{x.__class__}".format_map(...)), which is_safe_code cannot see.
_COMPUTE_FORBIDDEN_ATTRS = frozenset({"format", "format_map"})


def _build_compute_code(gathered: list[dict], snippet: str) -> str:
    """Prepend the gathered data as a json.loads literal so it is in scope for the snippet."""
    # Dedent first: generate_async_user_function re-indents the whole body, so a uniformly-indented
    # snippet concatenated after the zero-indent injection line would break under the wrapper indent.
    # Hex-escape brace/percent in the data literal: CodeBlock.execute Jinja-renders the code before
    # exec, so {{ }} / {% %} in web data would be corrupted or resolve secrets. Python decodes the
    # escapes back at runtime, but the rendered source contains no Jinja markers.
    literal = repr(json.dumps(gathered, default=str))
    literal = literal.replace("{", "\\x7b").replace("}", "\\x7d").replace("%", "\\x25")
    body = textwrap.dedent(snippet).strip("\n")
    return f"gathered_data = json.loads({literal})\n{body}\n"


def _assert_compute_code_safe(code: str) -> None:
    """Validate that compute code is data-only, bounded, and ends with the output contract."""
    # is_safe_code blocks dunders/blocked-attrs but admits imports of the sandbox modules (an alias would
    # carry a forbidden name past the bare-name check), and does not block the browser/async/regex/exec
    # names the sandbox exposes, unbounded loops, the .format dunder escape, or a guarded or
    # nested return that falls through to captured locals. Raise InsecureCodeDetected (caught by the
    # regenerate loop) on violation.
    # CodeBlock.execute Jinja-renders the whole code string before exec, and CODE blocks resolve
    # real secrets (is_safe_block_for_secrets=True). The gathered-data literal is hex-escaped in
    # _build_compute_code, so any opening Jinja tag here is from the LLM snippet body — e.g.
    # "{{ <param>_real_password }}" would render a live secret into the output. Fail closed.
    if "{{" in code or "{%" in code or "{#" in code:
        raise InsecureCodeDetected("compute code may not contain Jinja markers ({{, {%, or {#)")
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Await, ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith)):
            raise InsecureCodeDetected("compute code must be synchronous (no await/async)")
        if isinstance(node, (ast.While,)):
            raise InsecureCodeDetected("compute code may not use while loops")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise InsecureCodeDetected("compute code may not import modules")
        if isinstance(node, ast.Name) and node.id in _COMPUTE_FORBIDDEN_NAMES:
            raise InsecureCodeDetected(f"compute code may not reference '{node.id}'")
        if isinstance(node, ast.Attribute) and node.attr in _COMPUTE_FORBIDDEN_ATTRS:
            raise InsecureCodeDetected(f"compute code may not call '.{node.attr}'")
    # The deliverable must be the unconditional final statement. A guarded (`if x: return {...}`) or
    # nested return validates but falls through at runtime to the wrapper's captured-locals return,
    # leaking gathered_data instead of producing the output.
    last = tree.body[-1] if tree.body else None
    if not (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "output" for k in last.value.keys)
    ):
        raise InsecureCodeDetected('compute code must end with `return {"output": ...}` as the final statement')


async def _generate_compute_task(
    task_v2: TaskV2,
    workflow_id: str,
    plan: str,
    task_history: list[dict] | None = None,
) -> tuple[CodeBlock, list[BLOCK_YAML_TYPES], list[PARAMETER_YAML_TYPES]]:
    LOG.info(
        "Generating compute task",
        plan_type=type(plan).__name__,
        plan_length=len(plan) if isinstance(plan, str) else None,
    )
    context = skyvern_context.ensure_context()
    gathered = [record for record in (task_history or []) if record.get("extracted_data") is not None]
    if not gathered:
        raise ComputeTaskError("compute task generated without any gathered extracted_data in the task history")

    max_attempts = 3
    safe_code: str | None = None
    last_error: Exception | None = None
    prior_attempt: str | None = None
    safety_error: str | None = None
    for attempt in range(max_attempts):
        compute_prompt = prompt_engine.load_prompt(
            "task_v2_generate_compute_code",
            user_goal=task_v2.prompt,
            plan=plan,
            gathered_data=json.dumps(gathered, indent=2, default=str),
            local_datetime=datetime.now(context.tz_info).isoformat(),
            prior_attempt=prior_attempt,
            safety_error=safety_error,
        )
        compute_response = await _get_task_v2_llm_api_handler(task_v2)(
            compute_prompt,
            task_v2=task_v2,
            prompt_name="task_v2_generate_compute_code",
            organization_id=task_v2.organization_id,
            system_prompt=task_v2.workflow_system_prompt,
        )
        snippet = _strip_code_fences(str(compute_response.get("code") or ""))
        if not snippet.strip():
            last_error = InsecureCodeDetected("compute code generation returned empty code")
            prior_attempt = ""
            safety_error = 'You returned no code. Return a non-empty Python snippet ending with return {"output": ...}.'
            LOG.warning("Compute code generation returned empty code, retrying", attempt=attempt + 1)
            continue
        candidate = _build_compute_code(gathered, snippet)
        try:
            CodeBlock.is_safe_code(candidate)
            _assert_compute_code_safe(candidate)
            safe_code = candidate
            break
        except (InsecureCodeDetected, SyntaxError) as e:
            LOG.warning(
                "Generated compute code failed safety validation, retrying",
                attempt=attempt + 1,
                max_attempts=max_attempts,
                error=str(e),
            )
            last_error = e
            prior_attempt = snippet
            safety_error = str(e)

    if safe_code is None:
        raise last_error or InsecureCodeDetected("Failed to synthesize safe compute code")

    label = f"compute_{generate_random_string()}"
    # A non-null prompt is what makes the editor render the code-first node; "" is runtime-neutral
    # (every backend prompt check is truthiness based) and leaves the Goal for the user, because a
    # fabricated one would arm the AI fallback on a data-only block.
    code_block_yaml = CodeBlockYAML(label=label, code=safe_code, prompt="")
    output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=code_block_yaml,
    )
    return (
        CodeBlock(
            label=label,
            code=safe_code,
            parameters=[],
            prompt="",
            output_parameter=output_parameter,
        ),
        [code_block_yaml],
        [],
    )


async def _generate_navigation_task(
    workflow_id: str,
    workflow_permanent_id: str,
    workflow_run_id: str,
    navigation_goal: str,
    original_url: str | None = None,
    totp_verification_url: str | None = None,
    totp_identifier: str | None = None,
    complete_criterion: str | None = None,
    complete_criterion_is_untrusted: bool = False,
) -> tuple[NavigationBlock, list[BLOCK_YAML_TYPES], list[PARAMETER_YAML_TYPES]]:
    LOG.info("Generating navigation task", navigation_goal=navigation_goal, original_url=original_url)
    label = f"navigation_{generate_random_string()}"
    navigation_block_yaml = NavigationBlockYAML(
        label=label,
        url=original_url,
        navigation_goal=navigation_goal,
        totp_verification_url=totp_verification_url,
        totp_identifier=totp_identifier,
        complete_criterion=complete_criterion,
        complete_criterion_is_untrusted=complete_criterion_is_untrusted,
        complete_verification=bool(complete_criterion),
    )
    output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=navigation_block_yaml,
    )
    return (
        NavigationBlock(
            label=label,
            url=original_url,
            navigation_goal=navigation_goal,
            totp_verification_url=totp_verification_url,
            totp_identifier=totp_identifier,
            output_parameter=output_parameter,
            complete_criterion=complete_criterion,
            complete_criterion_is_untrusted=complete_criterion_is_untrusted,
            complete_verification=bool(complete_criterion),
        ),
        [navigation_block_yaml],
        [],
    )


async def _generate_goto_url_task(
    workflow_id: str,
    url: str,
) -> tuple[UrlBlock, list[BLOCK_YAML_TYPES], list[PARAMETER_YAML_TYPES]]:
    LOG.info("Generating goto url task", url=url)
    # create OutputParameter for the data_extraction block
    label = f"goto_url_{generate_random_string()}"

    url_block_yaml = UrlBlockYAML(
        label=label,
        url=url,
    )
    output_parameter = await app.WORKFLOW_SERVICE.create_output_parameter_for_block(
        workflow_id=workflow_id,
        block_yaml=url_block_yaml,
    )
    # create UrlBlock
    return (
        UrlBlock(
            label=label,
            url=url,
            output_parameter=output_parameter,
        ),
        [url_block_yaml],
        [],
    )


async def get_thought_timelines(
    *, task_v2_id: str, organization_id: str, cap_output_values: bool = False, workflow_run_id: str | None = None
) -> list[WorkflowRunTimeline]:
    thoughts = await app.DATABASE.observer.get_thoughts(
        task_v2_id=task_v2_id,
        organization_id=organization_id,
        thought_types=[
            ThoughtType.plan,
            ThoughtType.user_goal_check,
        ],
    )
    if thoughts:
        run_ids = {thought.workflow_run_id for thought in thoughts if thought.workflow_run_id}
        if workflow_run_id:
            run_ids.add(workflow_run_id)
        if not run_ids:
            task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
            if task_v2 and task_v2.workflow_run_id:
                run_ids.add(task_v2.workflow_run_id)
        access = await browser_session_artifact_access(
            organization_id,
            workflow_run_id=workflow_run_id or next(iter(run_ids), None),
            runnable_ids=[task_v2_id],
            include_run_tasks=True,
        )
        descendant_denied = any(
            not access.allowed
            for access in await asyncio.gather(
                *(child_run_artifact_access(organization_id, run_id) for run_id in run_ids)
            )
        )
        if descendant_denied:
            thoughts = [redact_descendant_entity(thought, preserve=THOUGHT_METADATA) for thought in thoughts]
        elif not access.allowed:
            thoughts = [access.redact_output(thought) for thought in thoughts]
    if cap_output_values:
        # A thought's generated text and structured output ride this response beside
        # block outputs and are rendered directly by the run-detail UI.
        thoughts = [
            thought.model_copy(
                update={
                    "output": truncate_oversized_response_value(
                        thought.output, thought_id=thought.observer_thought_id, field="output"
                    ),
                    **{
                        field: truncate_oversized_response_text(getattr(thought, field))
                        for field in ("user_input", "observation", "thought", "answer")
                    },
                }
            )
            for thought in thoughts
        ]
    return [
        WorkflowRunTimeline(
            type=WorkflowRunTimelineType.thought,
            thought=thought,
            created_at=thought.created_at,
            modified_at=thought.modified_at,
        )
        for thought in thoughts
    ]


async def get_task_v2(task_v2_id: str, organization_id: str | None = None) -> TaskV2 | None:
    return await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)


async def _update_task_v2_status(
    task_v2_id: str,
    status: TaskV2Status,
    organization_id: str | None = None,
    summary: str | None = None,
    output: dict[str, Any] | None = None,
    failure_category: list[dict] | None = None,
) -> TaskV2:
    keep_final_status = False
    if run_lease_tasks_enabled():
        current = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
        if current is not None and current.workflow_run_id:
            if not status.is_final():
                if await run_lease_lost(current.workflow_run_id):
                    return (
                        await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id) or current
                    )
            elif await run_lease_final_write_blocked(current.workflow_run_id):
                keep_final_status = True
    task_v2 = await app.DATABASE.observer.update_task_v2(
        task_v2_id,
        organization_id=organization_id,
        status=status,
        summary=summary,
        output=output,
        failure_category=failure_category,
        keep_final_status=keep_final_status,
    )
    if keep_final_status and task_v2.status != status:
        return task_v2
    if status in [TaskV2Status.completed, TaskV2Status.failed, TaskV2Status.terminated]:
        start_time = (
            task_v2.started_at.replace(tzinfo=UTC) if task_v2.started_at else task_v2.created_at.replace(tzinfo=UTC)
        )
        queued_seconds = (start_time - task_v2.created_at.replace(tzinfo=UTC)).total_seconds()
        duration_seconds = (datetime.now(UTC) - start_time).total_seconds()
        LOG.info(
            "Task v2 duration metrics",
            task_v2_id=task_v2_id,
            workflow_run_id=task_v2.workflow_run_id,
            duration_seconds=duration_seconds,
            queued_seconds=queued_seconds,
            task_v2_status=task_v2.status,
            organization_id=organization_id,
        )
    return task_v2


def _task_v2_final_write_refused(task_v2: TaskV2, status: TaskV2Status) -> bool:
    # Without leases, a concurrent writer's post-commit refresh must preserve the existing side effects.
    return run_lease_tasks_enabled() and task_v2.status != status


async def mark_task_v2_as_failed(
    task_v2_id: str,
    workflow_run_id: str | None = None,
    failure_reason: str | None = None,
    organization_id: str | None = None,
    failure_category: list[dict] | None = None,
    summary: str | None = None,
    output: dict[str, Any] | None = None,
) -> TaskV2:
    # This is the generic exception handler's writer, so a task already in another terminal state got there
    # through a writer whose run write or webhook may have raised mid-way: re-drive that writer instead.
    current = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
    if current is not None and current.status.is_final() and current.status != TaskV2Status.failed:
        LOG.info(
            "Rejecting failure: task v2 already in a different terminal state, re-driving that status",
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            task_v2_status=current.status,
        )
        if current.status == TaskV2Status.completed:
            return await mark_task_v2_as_completed(
                task_v2_id, workflow_run_id=workflow_run_id, organization_id=organization_id
            )
        if current.status == TaskV2Status.canceled:
            return await mark_task_v2_as_canceled(
                task_v2_id, workflow_run_id=workflow_run_id, organization_id=organization_id
            )
        if current.status == TaskV2Status.terminated:
            return await mark_task_v2_as_terminated(
                task_v2_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                failure_reason=failure_reason,
                failure_category=failure_category or current.failure_category,
            )
        if current.status == TaskV2Status.timed_out:
            return await mark_task_v2_as_timed_out(
                task_v2_id,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                failure_reason=failure_reason,
            )
        return current

    task_v2 = await _update_task_v2_status(
        task_v2_id,
        organization_id=organization_id,
        status=TaskV2Status.failed,
        summary=summary,
        output=output,
        failure_category=failure_category,
    )
    if _task_v2_final_write_refused(task_v2, TaskV2Status.failed):
        return task_v2
    if workflow_run_id:
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_failed(
            workflow_run_id,
            failure_reason=failure_reason or "Skyvern task 2.0 failed",
            failure_category=failure_category,
            _on_terminal_write=_hold_terminal_write(task_v2_id, workflow_run_id),
        )

    # Add task failure tag to trace
    otel_trace.get_current_span().set_attribute("task.completion_status", "failed")

    await send_task_v2_webhook(task_v2)
    return task_v2


async def mark_task_v2_as_completed(
    task_v2_id: str,
    workflow_run_id: str | None = None,
    organization_id: str | None = None,
    summary: str | None = None,
    output: dict[str, Any] | None = None,
) -> TaskV2:
    task_v2 = await _update_task_v2_status(
        task_v2_id,
        organization_id=organization_id,
        status=TaskV2Status.completed,
        summary=summary,
        output=output,
    )
    if _task_v2_final_write_refused(task_v2, TaskV2Status.completed):
        return task_v2
    if workflow_run_id:
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_completed(workflow_run_id)

    # Add task completion tag to trace
    otel_trace.get_current_span().set_attribute("task.completion_status", "completed")

    await send_task_v2_webhook(task_v2)
    return task_v2


class _CancelRunKwargs(TypedDict, total=False):
    requested_externally: bool


async def mark_task_v2_as_canceled(
    task_v2_id: str,
    workflow_run_id: str | None = None,
    organization_id: str | None = None,
    on_transition: Callable[[], Awaitable[None]] | None = None,
    audit_actor: RequestPrincipal | None = None,
    *,
    requested_externally: bool = False,
) -> TaskV2:
    cancel_kwargs: _CancelRunKwargs = {"requested_externally": True} if requested_externally else {}
    current = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
    transitioned = False
    task_v2: TaskV2 | None = None
    if current is not None and current.status.is_final() and current.status != TaskV2Status.canceled:
        LOG.info(
            "Rejecting cancel: task v2 already in a different terminal state",
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            task_v2_status=current.status,
        )
        if workflow_run_id:
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled(workflow_run_id, **cancel_kwargs)
        return current

    if current is not None and current.status != TaskV2Status.canceled:
        transitioned = await app.DATABASE.observer.update_task_v2_status_if_not_final(
            task_v2_id=task_v2_id,
            organization_id=current.organization_id,
            status=TaskV2Status.canceled,
            audit_actor=audit_actor,
        )
        if not transitioned:
            task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
            if task_v2 is None:
                raise TaskV2NotFound(task_v2_id=task_v2_id)
        if not transitioned and task_v2 is not None and task_v2.status != TaskV2Status.canceled:
            if task_v2.status.is_final() and workflow_run_id:
                await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled(workflow_run_id, **cancel_kwargs)
            return task_v2
    else:
        task_v2 = await _update_task_v2_status(
            task_v2_id,
            organization_id=organization_id,
            status=TaskV2Status.canceled,
        )
        if _task_v2_final_write_refused(task_v2, TaskV2Status.canceled):
            return task_v2

    async def _finish_cancel() -> TaskV2:
        nonlocal task_v2
        if transitioned and on_transition is not None:
            try:
                await on_transition()
            except asyncio.CancelledError:
                pass
        if task_v2 is None:
            task_v2 = await app.DATABASE.observer.get_task_v2(task_v2_id, organization_id=organization_id)
            if task_v2 is None:
                raise TaskV2NotFound(task_v2_id=task_v2_id)
        if workflow_run_id:
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled(workflow_run_id, **cancel_kwargs)

        otel_trace.get_current_span().set_attribute("task.completion_status", "canceled")
        await send_task_v2_webhook(task_v2)
        return task_v2

    if transitioned:
        # The task row is committed; finish propagating cancellation before honoring a request disconnect.
        completion = asyncio.create_task(_finish_cancel())
        try:
            return await asyncio.shield(completion)
        except asyncio.CancelledError:
            await asyncio.shield(completion)
            raise
    return await _finish_cancel()


async def mark_task_v2_as_terminated(
    task_v2_id: str,
    workflow_run_id: str | None = None,
    organization_id: str | None = None,
    failure_reason: str | None = None,
    failure_category: list[dict] | None = None,
) -> TaskV2:
    task_v2 = await _update_task_v2_status(
        task_v2_id,
        organization_id=organization_id,
        status=TaskV2Status.terminated,
        failure_category=failure_category,
    )
    if _task_v2_final_write_refused(task_v2, TaskV2Status.terminated):
        return task_v2
    if workflow_run_id:
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_terminated(
            workflow_run_id,
            failure_reason,
            failure_category=failure_category,
            _on_terminal_write=_hold_terminal_write(task_v2_id, workflow_run_id),
        )

    # Add task terminated tag to trace
    otel_trace.get_current_span().set_attribute("task.completion_status", "terminated")

    await send_task_v2_webhook(task_v2)
    return task_v2


async def mark_task_v2_as_timed_out(
    task_v2_id: str,
    workflow_run_id: str | None = None,
    organization_id: str | None = None,
    failure_reason: str | None = None,
    fallback_workflow_run: WorkflowRun | None = None,
    workflow_repair_webhook_wait_seconds: float | None = None,
) -> TaskV2:
    task_v2 = await _update_task_v2_status(
        task_v2_id,
        organization_id=organization_id,
        status=TaskV2Status.timed_out,
    )
    if _task_v2_final_write_refused(task_v2, TaskV2Status.timed_out):
        return task_v2

    async def repair_workflow_run() -> None:
        nonlocal fallback_workflow_run
        if workflow_run_id:
            if fallback_workflow_run is None:
                # Current callers with a linked run already supply this row. Keep
                # the lookup for future direct callers so a failed status CAS still
                # has a safe fallback if the follow-up refresh also fails.
                fallback_workflow_run = await app.WORKFLOW_SERVICE.get_workflow_run(
                    workflow_run_id,
                    organization_id=organization_id,
                )
            await app.WORKFLOW_SERVICE.mark_workflow_run_as_timed_out(
                workflow_run_id,
                failure_reason,
                fallback_workflow_run=fallback_workflow_run,
                _on_terminal_write=_hold_terminal_write(task_v2_id, workflow_run_id),
            )

    repair_task = asyncio.create_task(repair_workflow_run())
    await asyncio.wait({repair_task}, timeout=workflow_repair_webhook_wait_seconds)

    otel_trace.get_current_span().set_attribute("task.completion_status", "timed_out")
    webhook_error: Exception | None = None
    if task_v2.webhook_failure_reason == TASK_V2_TIMEOUT_WEBHOOK_DELIVERED_SENTINEL:
        LOG.info(
            "Skipping previously delivered task v2 timeout webhook",
            task_v2_id=task_v2.observer_cruise_id,
        )
    else:
        try:
            await send_task_v2_webhook(task_v2, success_marker=TASK_V2_TIMEOUT_WEBHOOK_DELIVERED_SENTINEL)
        except Exception as exc:
            webhook_error = exc

    workflow_timeout_error: Exception | None = None
    try:
        await repair_task
    except Exception as exc:
        workflow_timeout_error = exc

    if workflow_timeout_error is not None:
        if webhook_error is not None:
            raise workflow_timeout_error from webhook_error
        raise workflow_timeout_error
    if webhook_error is not None:
        raise webhook_error

    return task_v2


async def update_task_v2_status_to_workflow_run_status(
    task_v2_id: str,
    workflow_run_status: WorkflowRunStatus,
    organization_id: str,
) -> TaskV2:
    task_v2 = await _update_task_v2_status(
        task_v2_id,
        organization_id=organization_id,
        status=TaskV2Status(workflow_run_status),
    )
    return task_v2


def _get_extracted_data_from_block_result(
    block_result: BlockResult,
    task_type: str,
    task_v2_id: str | None = None,
    workflow_run_id: str | None = None,
) -> Any | None:
    """Extract data from block result based on task type.

    Args:
        block_result: The result from block execution
        task_type: Type of task ("extract", "navigate", "loop", or "compute")
        task_v2_id: Optional ID for logging
        workflow_run_id: Optional ID for logging

    Returns:
        Extracted data if available, None otherwise
    """
    if task_type in ("extract", "navigate"):
        if (
            isinstance(block_result.output_parameter_value, dict)
            and "extracted_information" in block_result.output_parameter_value
            and block_result.output_parameter_value["extracted_information"]
        ):
            return block_result.output_parameter_value["extracted_information"]
    elif task_type == "loop":
        # if loop task has data extraction, add it to the task history
        # WARNING: the assumption here is that the output_paremeter_value is a list of list of dicts
        #          output_parameter_value data structure is not consistent across all the blocks
        if block_result.output_parameter_value and isinstance(block_result.output_parameter_value, list):
            loop_output_overall = []
            for inner_loop_output in block_result.output_parameter_value:
                inner_loop_output_overall = []
                if not isinstance(inner_loop_output, list):
                    LOG.warning(
                        "Inner loop output is not a list",
                        **llm_response_log_metadata(inner_loop_output),
                        task_v2_id=task_v2_id,
                        workflow_run_id=workflow_run_id,
                        workflow_run_block_id=block_result.workflow_run_block_id,
                    )
                    continue
                for inner_output in inner_loop_output:
                    if not isinstance(inner_output, dict):
                        LOG.warning(
                            "inner output is not a dict",
                            **llm_response_log_metadata(inner_output),
                            task_v2_id=task_v2_id,
                            workflow_run_id=workflow_run_id,
                            workflow_run_block_id=block_result.workflow_run_block_id,
                        )
                        continue
                    output_value = inner_output.get("output_value", {})
                    if not isinstance(output_value, dict):
                        LOG.warning(
                            "output_value is not a dict",
                            **llm_response_log_metadata(output_value),
                            task_v2_id=task_v2_id,
                            workflow_run_id=workflow_run_id,
                            workflow_run_block_id=block_result.workflow_run_block_id,
                        )
                        continue
                    payload = output_value.get("extracted_information")
                    if not payload:
                        continue
                    if is_non_completed_envelope(output_value):
                        payload = {
                            "status": output_value["status"],
                            "failure_reason": output_value["failure_reason"],
                            "extracted_information": payload,
                        }
                    inner_loop_output_overall.append(payload)
                loop_output_overall.append(inner_loop_output_overall)
            return loop_output_overall if loop_output_overall else None
    elif task_type == "compute":
        if (
            isinstance(block_result.output_parameter_value, dict)
            and "output" in block_result.output_parameter_value
            and block_result.output_parameter_value["output"] is not None
        ):
            return block_result.output_parameter_value["output"]
    return None


async def _get_navigate_complete_output(
    block_result: BlockResult,
    organization_id: str | None,
    task_v2_id: str | None = None,
    workflow_run_id: str | None = None,
) -> Any:
    """Recover a navigate block's terminal answer from its verifying COMPLETE action.

    Falls back through response, output, then reasoning, capping str candidates.
    """
    if not isinstance(block_result.output_parameter_value, dict):
        return None
    task_id = block_result.output_parameter_value.get("task_id")
    if not task_id:
        return None
    try:
        # Hydrated: `output` is a base Action field with no ActionModel column, so the base read
        # would resolve it to None and make this function's documented fallback dead.
        actions = await app.DATABASE.tasks.get_task_actions_hydrated(task_id=task_id, organization_id=organization_id)
    except Exception:
        LOG.warning(
            "Failed to load navigate task actions; skipping terminal-output recovery",
            task_id=task_id,
            task_v2_id=task_v2_id,
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )
        return None
    for action in reversed(actions):
        if action.action_type != ActionType.COMPLETE:
            continue
        for candidate in (action.response, action.output, action.reasoning):
            if not candidate:
                continue
            if isinstance(candidate, str):
                if len(candidate) > NAVIGATE_TERMINAL_OUTPUT_MAX_CHARS:
                    LOG.warning(
                        "Truncating navigate terminal output before writing to task_history",
                        task_id=task_id,
                        original_length=len(candidate),
                        cap=NAVIGATE_TERMINAL_OUTPUT_MAX_CHARS,
                        task_v2_id=task_v2_id,
                        workflow_run_id=workflow_run_id,
                    )
                    return candidate[:NAVIGATE_TERMINAL_OUTPUT_MAX_CHARS]
                return candidate
            # Structured output (dict/list from CUA engines) can't be sliced without
            # corrupting it, so drop an oversized one entirely (forcing a separate extract
            # task) rather than let it bloat the task_history fed to the planner.
            structured_len = len(str(candidate))
            if structured_len > NAVIGATE_STRUCTURED_OUTPUT_MAX_CHARS:
                LOG.warning(
                    "Dropping oversized structured navigate terminal output; expecting a separate extract task",
                    task_id=task_id,
                    approx_length=structured_len,
                    task_v2_id=task_v2_id,
                    workflow_run_id=workflow_run_id,
                )
                return None
            return candidate
        # Only the terminal COMPLETE is authoritative: if it carries no data,
        # don't fall back to a stale earlier COMPLETE.
        return None
    return None


async def _persist_completion_tab_screenshots(browser_state: BrowserState, thought: Thought) -> int:
    """Persist one SCREENSHOT_LLM per open tab at task_v2 completion (see capture_open_tab_screenshots).

    Skips single-tab runs: the lone active tab is already captured by the completion check.
    """

    async def _persist(frame: bytes) -> None:
        await app.ARTIFACT_MANAGER.create_thought_artifact(
            thought=thought,
            artifact_type=ArtifactType.SCREENSHOT_LLM,
            data=frame,
        )

    captured = await capture_open_tab_screenshots(browser_state, persist=_persist, skip_single_tab=True)
    LOG.info(
        "Captured end-state per-tab screenshots at task_v2 completion",
        captured=captured,
        observer_thought_id=thought.observer_thought_id,
    )
    return captured


def _parse_task_v2_summary_response(resp: Any) -> tuple[str | None, Any]:
    """Extract (description, output) from a task_v2_summary reply, tolerating envelope
    non-compliance.

    The summary prompt requires a {"description", "output"} envelope, but when the user
    goal defines its own output contract the model sometimes follows that contract
    instead, emitting the deliverable at the top level of the reply. In that case the
    reply itself IS the output; dropping it loses the run's extracted_information
    (SKY-14004). The recovered payload keeps every data key — including a user-schema
    "description" — so a goal-defined contract survives verbatim; only null envelope
    slots are dropped.

    The LLM handler runs with force_dict=True, so non-dict replies cannot reach this
    parser in production; they are handled defensively.
    """
    if not isinstance(resp, dict):
        return None, None
    description = resp.get("description")
    if not isinstance(description, str):
        description = None
    output = resp.get("output")
    if output is None:
        # Data beyond a compliant envelope: any key besides "output", except a
        # "description" holding the envelope's string (or null) slot. A non-str,
        # non-null "description" is user data, not the envelope.
        has_payload = any(
            key != "description" or (value is not None and not isinstance(value, str))
            for key, value in resp.items()
            if key != "output"
        )
        if has_payload:
            output = {
                key: value
                for key, value in resp.items()
                if key != "output" and not (key == "description" and value is None)
            }
            LOG.info(
                "Recovered task_v2 summary output from non-envelope response",
                recovered_keys_count=len(output),
            )
    return description, output


async def _generate_task_v2_deliverable(
    task_v2: TaskV2,
    task_history: list[dict],
    context: SkyvernContext,
    screenshots: list[bytes] | None = None,
    is_partial: bool = False,
) -> tuple[str | None, Any]:
    # is_partial=True renders the best-effort variant of the summary prompt; does not change task status.
    thought = await app.DATABASE.observer.create_thought(
        task_v2_id=task_v2.observer_cruise_id,
        organization_id=task_v2.organization_id,
        workflow_run_id=task_v2.workflow_run_id,
        workflow_id=task_v2.workflow_id,
        workflow_permanent_id=task_v2.workflow_permanent_id,
        thought_type=ThoughtType.user_goal_check,
        thought_scenario=ThoughtScenario.summarization,
    )
    task_v2_summary_prompt = prompt_engine.load_prompt(
        "task_v2_summary",
        user_goal=task_v2.prompt,
        task_history=task_history,
        extracted_information_schema=task_v2.extracted_information_schema,
        is_partial=is_partial,
        local_datetime=datetime.now(context.tz_info).isoformat(),
    )
    task_v2_summary_resp = await _get_task_v2_llm_api_handler(task_v2)(
        prompt=task_v2_summary_prompt,
        screenshots=screenshots,
        thought=thought,
        prompt_name="task_v2_summary",
        system_prompt=task_v2.workflow_system_prompt,
    )
    LOG.info(
        "Task v2 summary response",
        **llm_response_log_metadata(task_v2_summary_resp),
        is_partial=is_partial,
    )

    summary_description, summarized_output = _parse_task_v2_summary_response(task_v2_summary_resp)
    await app.DATABASE.observer.update_thought(
        thought_id=thought.observer_thought_id,
        organization_id=task_v2.organization_id,
        thought=summary_description,
        output=task_v2_summary_resp,
    )
    return (
        skyvern_context.redact_new_account_passwords_as_note(summary_description),
        skyvern_context.show_new_account_passwords(summarized_output),
    )


async def _best_effort_failure_deliverable(
    task_v2: TaskV2,
    task_history: list[dict],
    context: SkyvernContext,
) -> tuple[str | None, Any]:
    # Never raises: deliverable synthesis must not interfere with terminal failure handling.
    # Screenshots are skipped — synthesized from task_history; the failure paths already screenshot.
    if not task_history:
        return None, None
    try:
        return await _generate_task_v2_deliverable(
            task_v2=task_v2,
            task_history=task_history,
            context=context,
            screenshots=None,
            is_partial=True,
        )
    except Exception:
        LOG.warning(
            "Failed to synthesize best-effort deliverable for failing task v2",
            exc_info=True,
            task_v2_id=task_v2.observer_cruise_id,
            workflow_run_id=task_v2.workflow_run_id,
        )
        return None, None


async def _summarize_task_v2(
    task_v2: TaskV2,
    task_history: list[dict],
    context: SkyvernContext,
    screenshots: list[bytes] | None = None,
    completed_block: tuple[BlockTypeVar, BlockResult] | None = None,
) -> TaskV2:
    summary_description, summarized_output = await _generate_task_v2_deliverable(
        task_v2=task_v2,
        task_history=task_history,
        context=context,
        screenshots=screenshots,
        is_partial=False,
    )
    if task_v2.workflow_run_id is not None:
        lost_task_v2 = await _fail_task_v2_after_browser_loss(
            task_v2.observer_cruise_id, task_v2.workflow_run_id, task_v2.organization_id, completed_block
        )
        if lost_task_v2 is not None:
            return lost_task_v2
    return await mark_task_v2_as_completed(
        task_v2_id=task_v2.observer_cruise_id,
        workflow_run_id=task_v2.workflow_run_id,
        organization_id=task_v2.organization_id,
        summary=summary_description,
        output=summarized_output,
    )


async def build_task_v2_run_response(task_v2: TaskV2, cap_output_values: bool = False) -> TaskRunResponse:
    """Build TaskRunResponse object for webhook backward compatibility."""
    from skyvern.services import workflow_service  # noqa: PLC0415

    workflow_run_resp = None
    if task_v2.workflow_run_id:
        try:
            workflow_run_resp = await workflow_service.get_workflow_run_response(
                task_v2.workflow_run_id,
                organization_id=task_v2.organization_id,
                cap_output_values=cap_output_values,
            )
        except Exception:
            LOG.warning(
                "Failed to get workflow run response for task v2 webhook",
                exc_info=True,
                task_v2_id=task_v2.observer_cruise_id,
            )

    access = await browser_session_artifact_access(
        task_v2.organization_id,
        session_ids=[task_v2.browser_session_id],
        workflow_run_id=task_v2.workflow_run_id,
        runnable_ids=[task_v2.observer_cruise_id],
    )
    descendant_denied = bool(
        task_v2.workflow_run_id
        and not (await child_run_artifact_access(task_v2.organization_id, task_v2.workflow_run_id)).allowed
    )
    artifacts_accessible = access.allowed and not descendant_denied
    task_v2 = (
        redact_descendant_entity(task_v2, preserve=TASK_V2_METADATA)
        if descendant_denied
        else access.redact_output(task_v2)
    )
    output = task_v2.output

    app_url = None
    if task_v2.workflow_run_id:
        app_url = f"{settings.SKYVERN_APP_URL.rstrip('/')}/runs/{task_v2.workflow_run_id}"

    return TaskRunResponse(
        run_id=task_v2.observer_cruise_id,
        run_type=RunType.task_v2,
        status=task_v2.status,
        output=(
            truncate_oversized_response_value(output, task_v2_id=task_v2.observer_cruise_id)
            if cap_output_values
            else output
        ),
        failure_reason=workflow_run_resp.failure_reason if workflow_run_resp else None,
        queued_at=task_v2.queued_at,
        started_at=task_v2.started_at,
        finished_at=task_v2.finished_at,
        created_at=task_v2.created_at,
        modified_at=task_v2.modified_at,
        recording_url=workflow_run_resp.recording_url if workflow_run_resp and artifacts_accessible else None,
        recording_archived=workflow_run_resp.recording_archived
        if workflow_run_resp and artifacts_accessible
        else False,
        screenshot_urls=workflow_run_resp.screenshot_urls if workflow_run_resp and artifacts_accessible else None,
        downloaded_files=workflow_run_resp.downloaded_files if workflow_run_resp and artifacts_accessible else None,
        app_url=app_url,
        run_request=TaskRunRequest(
            engine=RunEngine.skyvern_v2,
            otp_request_id=task_v2.otp_request_id,
            prompt=task_v2.prompt or "",
            url=task_v2.url,
            webhook_url=task_v2.webhook_callback_url,
            totp_identifier=task_v2.totp_identifier,
            totp_url=task_v2.totp_verification_url,
            proxy_location=task_v2.proxy_location,
            data_extraction_schema=task_v2.extracted_information_schema,
            error_code_mapping=task_v2.error_code_mapping,
        ),
        errors=workflow_run_resp.errors if workflow_run_resp else None,
        step_count=workflow_run_resp.step_count if workflow_run_resp else None,
    )


async def send_task_v2_webhook(task_v2: TaskV2, *, success_marker: str = "") -> None:
    if not task_v2.webhook_callback_url:
        return
    deferred = _deferred_task_v2_webhooks.get()
    if deferred is not None and task_v2.observer_cruise_id in deferred:
        deferred[task_v2.observer_cruise_id].success_marker = success_marker
        return
    # Strip whitespace from the webhook URL to handle user input with leading/trailing spaces
    task_v2.webhook_callback_url = task_v2.webhook_callback_url.strip()
    organization_id = task_v2.organization_id
    if not organization_id:
        return
    api_key = await app.DATABASE.organizations.get_webhook_signing_api_key(organization_id)
    if not api_key:
        LOG.warning(
            "No valid API key found for the organization of task v2",
            task_v2_id=task_v2.observer_cruise_id,
        )
        return
    try:
        # build the task v2 response with backward compatible data
        task_run_response = await build_task_v2_run_response(task_v2)
        task_run_response_json = task_run_response.model_dump_json(exclude={"run_request"})
        payload_json = task_v2.model_dump_json(by_alias=True)
        payload_dict = json.loads(payload_json)
        payload_dict.update(json.loads(task_run_response_json))
        signed_data = generate_skyvern_webhook_signature(payload=payload_dict, api_key=api_key.token)
        payload = signed_data.signed_payload
        headers = signed_data.headers
        LOG.info(
            "Sending task v2 response to webhook callback url",
            task_v2_id=task_v2.observer_cruise_id,
            webhook_callback_url=task_v2.webhook_callback_url,
            payload_length=len(payload),
            header_keys=sorted(headers.keys()),
        )
        try:
            resp = await deliver_webhook_with_retries(
                url=task_v2.webhook_callback_url,
                payload=payload,
                headers=headers,
                timeout_seconds=30.0,
                organization_id=task_v2.organization_id,
                run_id=task_v2.observer_cruise_id,
            )
        except Exception as delivery_error:
            failure_reason = stored_no_response_failure_reason(organization_id, delivery_error)
            status_code = status_code_from_exception(delivery_error)
            LOG.warning(
                "Task v2 webhook delivery failed after attempting delivery",
                task_v2_id=task_v2.observer_cruise_id,
                organization_id=task_v2.organization_id,
                error=describe_delivery_error(delivery_error),
                status_code=status_code,
                error_reason=format_http_log_reason(status_code) if status_code is not None else failure_reason,
                exc_info=True,
            )
            try:
                await app.DATABASE.observer.update_task_v2(
                    task_v2_id=task_v2.observer_cruise_id,
                    organization_id=task_v2.organization_id,
                    webhook_failure_reason=failure_reason,
                )
            except Exception:
                LOG.warning(
                    "Failed to record task v2 webhook delivery error",
                    task_v2_id=task_v2.observer_cruise_id,
                    exc_info=True,
                )
            raise
        if resp.status_code >= 200 and resp.status_code < 300:
            LOG.info(
                "Task v2 webhook sent successfully",
                task_v2_id=task_v2.observer_cruise_id,
                resp_code=resp.status_code,
                resp_body_bytes=len(resp.content),
            )
            await app.DATABASE.observer.update_task_v2(
                task_v2_id=task_v2.observer_cruise_id,
                organization_id=task_v2.organization_id,
                webhook_failure_reason=success_marker,
            )
        else:
            resp_text = await aiohttp_helper.decode_response_text_off_loop(
                resp.headers.get("content-type", ""), resp.content
            )
            failure_reason = stored_http_failure_reason(organization_id, resp.status_code, resp_text)
            LOG.info(
                "Task v2 webhook failed",
                task_v2_id=task_v2.observer_cruise_id,
                resp_code=resp.status_code,
                resp_body_bytes=len(resp.content),
                status_code=resp.status_code,
                error_reason=format_http_log_reason(resp.status_code),
            )
            await app.DATABASE.observer.update_task_v2(
                task_v2_id=task_v2.observer_cruise_id,
                organization_id=task_v2.organization_id,
                webhook_failure_reason=failure_reason,
            )
    except Exception as e:
        raise FailedToSendWebhook(task_v2_id=task_v2.observer_cruise_id) from e
