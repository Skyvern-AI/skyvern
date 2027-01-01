"""
Service for detecting user-defined errors when tasks fail.

This module provides a centralized error detection service that can be used
by both agent execution and script execution to detect user-defined errors
based on the current page state or failure context.
"""

import asyncio
import json
from datetime import datetime

import structlog
from playwright.async_api import Page

from skyvern.errors.errors import UserDefinedError, filter_to_user_defined_codes
from skyvern.exceptions import FailedToTakeScreenshot, MissingBrowserStatePage, ScrapingFailed
from skyvern.forge import app
from skyvern.forge.antibot_evidence import prompt_evidence_str
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import get_org_aware_primary_llm_api_handler
from skyvern.forge.sdk.api.llm.utils import llm_response_log_metadata
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.schemas.tasks import Task
from skyvern.services.action_service import get_action_history
from skyvern.webeye.actions.handler import _match_user_defined_error_from_reasoning, extract_user_defined_errors
from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()


async def detect_user_defined_errors_for_task(
    task: Task,
    step: Step,
    browser_state: BrowserState | None = None,
    failure_reason: str | None = None,
    match_reasoning: bool = True,
) -> list[UserDefinedError]:
    """Uses the page when it can be read, otherwise the failure context; returns [] when detection fails.
    With match_reasoning=False the model still reads the failure reason, but no code is matched by its name there."""
    # Skip detection if no error_code_mapping defined
    if not task.error_code_mapping:
        LOG.debug(
            "No error_code_mapping defined for task, skipping error detection",
            task_id=task.task_id,
            step_id=step.step_id,
        )
        return []

    detected: list[UserDefinedError] = []
    try:
        page = None
        if browser_state is not None:
            try:
                page = await browser_state.get_working_page()
            except Exception:
                LOG.warning(
                    "Could not get working page for error detection",
                    task_id=task.task_id,
                    step_id=step.step_id,
                    exc_info=True,
                )
        if browser_state is not None and page is not None:
            LOG.info(
                "Using page-based error detection",
                task_id=task.task_id,
                step_id=step.step_id,
                url=page.url,
            )
            from_page = await _detect_errors_from_page(task, step, page, browser_state, failure_reason, match_reasoning)
            if from_page is None:
                LOG.info(
                    "Page could not be read for error detection, using context-based error detection",
                    task_id=task.task_id,
                    step_id=step.step_id,
                    has_failure_reason=failure_reason is not None,
                )
                detected = await _detect_errors_from_context(task, step, failure_reason)
            else:
                detected = from_page
        else:
            LOG.info(
                "Browser state or page not available, using context-based error detection",
                task_id=task.task_id,
                step_id=step.step_id,
                has_browser_state=browser_state is not None,
                has_failure_reason=failure_reason is not None,
            )
            detected = await _detect_errors_from_context(task, step, failure_reason)

    except asyncio.CancelledError:
        # Don't swallow cancellation - let it propagate
        raise
    except Exception:
        # Gracefully handle any errors during detection
        # Error detection failure should never prevent task from failing
        LOG.warning(
            "Failed to detect user-defined errors, continuing with task failure",
            task_id=task.task_id,
            step_id=step.step_id,
            exc_info=True,
        )
    if match_reasoning and not detected and failure_reason:
        # Also overrides a model that read the reason and answered no code, as the page path's own match already does.
        # Only a single code named verbatim counts; a description substring is too loose to stand on its own.
        detected = _match_user_defined_error_from_reasoning(task, step, failure_reason, codes_only=True)
    return detected


async def _detect_errors_from_page(
    task: Task,
    step: Step,
    page: Page,
    browser_state: BrowserState,
    failure_reason: str | None,
    match_reasoning: bool,
) -> list[UserDefinedError] | None:
    """Returns None when the page could not be read; [] when the detector read it and named no code."""
    LOG.info(
        "Scraping page for error detection",
        task_id=task.task_id,
        step_id=step.step_id,
        url=page.url,
    )
    try:
        scraped_page = await browser_state.scrape_website(
            url=page.url,
            cleanup_element_tree=app.AGENT_FUNCTION.cleanup_element_tree_factory(
                task=task,
                step=step,
                engine_selection=browser_state.engine_selection,
            ),
            take_screenshots=True,
            draw_boxes=False,
        )
    except Exception:
        LOG.warning(
            "Failed to scrape page for error detection",
            task_id=task.task_id,
            step_id=step.step_id,
            exc_info=True,
        )
        return None

    if scraped_page is None:
        LOG.warning(
            "Failed to scrape page for error detection",
            task_id=task.task_id,
            step_id=step.step_id,
        )
        return None

    try:
        LOG.info(
            "Calling extract_user_defined_errors with full page context",
            task_id=task.task_id,
            step_id=step.step_id,
            error_code_mapping=task.error_code_mapping,
        )
        user_defined_errors = await extract_user_defined_errors(
            task=task,
            step=step,
            scraped_page=scraped_page,
            reasoning=failure_reason,
            match_reasoning=match_reasoning,
        )

        LOG.info(
            "Detected user-defined errors from page",
            task_id=task.task_id,
            step_id=step.step_id,
            error_count=len(user_defined_errors),
        )

        return user_defined_errors

    except Exception as exc:
        LOG.warning(
            "Failed to detect errors from page",
            task_id=task.task_id,
            step_id=step.step_id,
            exc_info=True,
        )
        # The detector re-scrapes before its model call, so a scrape error here also means the page went unread. A
        # failed model call is not retried through the context path, which would send the same request again.
        return None if isinstance(exc, (ScrapingFailed, FailedToTakeScreenshot, MissingBrowserStatePage)) else []


async def _detect_errors_from_context(
    task: Task,
    step: Step,
    failure_reason: str | None,
) -> list[UserDefinedError]:
    """
    Detect errors using only failure context when page is not available.

    This is used for early failures (e.g., navigation failures, browser init failures)
    where we don't have access to the page or screenshots.
    """
    try:
        # Get current timezone
        context = skyvern_context.current()
        tz_info = datetime.now().astimezone().tzinfo
        if context and context.tz_info:
            tz_info = context.tz_info

        # Try to get action history even without page - may provide useful context

        action_history = []
        try:
            action_history = await get_action_history(task=task, current_step=step)
        except Exception:
            LOG.debug(
                "Could not retrieve action history for context-based detection",
                task_id=task.task_id,
                step_id=step.step_id,
            )

        # Build a degraded prompt with available context
        # Note: No screenshots, no HTML elements, but we try to include action history if available
        prompt = prompt_engine.load_prompt(
            "surface-user-defined-errors",
            navigation_goal=task.navigation_goal or "",
            navigation_payload_str=json.dumps(task.navigation_payload or {}),
            elements=[],
            current_url="",
            action_history=json.dumps(action_history),
            error_code_mapping_str=json.dumps(task.error_code_mapping),
            antibot_evidence_str=prompt_evidence_str(task),
            local_datetime=datetime.now(tz_info).isoformat(),
            reasoning=failure_reason,
        )

        # Call LLM without screenshots
        LOG.info(
            "Calling LLM to detect user-defined errors from context only",
            task_id=task.task_id,
            step_id=step.step_id,
            error_code_mapping=task.error_code_mapping,
            failure_reason=failure_reason,
        )
        json_response = await get_org_aware_primary_llm_api_handler(default=app.EXTRACTION_LLM_API_HANDLER)(
            prompt=prompt,
            screenshots=[],  # No screenshots available
            step=step,
            prompt_name="surface-user-defined-errors",
        )

        # Parse and validate errors
        errors_list = json_response.get("errors", [])
        user_defined_errors = []

        for error_dict in errors_list:
            try:
                user_defined_error = UserDefinedError.model_validate(error_dict)
                user_defined_errors.append(user_defined_error)
            except Exception as exc:
                LOG.warning(
                    "Failed to validate user-defined error",
                    task_id=task.task_id,
                    step_id=step.step_id,
                    **llm_response_log_metadata(error_dict),
                    error_type=type(exc).__name__,
                )

        user_defined_errors, dropped = filter_to_user_defined_codes(user_defined_errors, task.error_code_mapping)
        if dropped:
            LOG.warning(
                "Dropped LLM-returned error codes not in user error_code_mapping",
                task_id=task.task_id,
                step_id=step.step_id,
                dropped_count=len(dropped),
                allowed_codes_count=len(task.error_code_mapping or {}),
            )

        LOG.info(
            "Detected user-defined errors from context",
            task_id=task.task_id,
            step_id=step.step_id,
            error_count=len(user_defined_errors),
        )

        return user_defined_errors

    except Exception as exc:
        LOG.warning(
            "Failed to detect errors from context",
            task_id=task.task_id,
            step_id=step.step_id,
            error_type=type(exc).__name__,
        )
        return []
