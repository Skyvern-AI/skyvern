"""
Unit tests for ScriptSkyvernPage.

Tests _wait_for_page_ready_before_action (regression test for self._page bug, PR #8425),
_ensure_element_ids_on_page (injects unique_id attrs after page navigation),
terminate() (raises ScriptTerminationException for Code 2.0 cached execution),
and wait() (accepts both seconds= and timeout_ms= parameter styles).
"""

import asyncio
import contextlib
import inspect
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

import skyvern.forge.api_app as api_app_module
import skyvern.forge.sdk.artifact.manager as artifact_manager_module
import skyvern.forge.sdk.artifact.storage.base as storage_base_module
import skyvern.forge.sdk.artifact.storage.local as local_storage_module
import skyvern.forge.sdk.workflow.service as workflow_service_module
import skyvern.library.embedded_server_factory as embedded_server_module
import skyvern.webeye.utils.page as page_utils
from skyvern.config import settings
from skyvern.constants import NAVIGATION_MAX_RETRY_TIME
from skyvern.core.script_generations import skyvern_page as skyvern_page_module
from skyvern.core.script_generations.real_skyvern_page_ai import RealSkyvernPageAi
from skyvern.core.script_generations.script_skyvern_page import ScriptSkyvernPage
from skyvern.core.script_generations.skyvern_page import ResolvedSensitiveValue, SkyvernPage
from skyvern.errors.errors import UserDefinedError
from skyvern.exceptions import (
    FailedToNavigateToUrl,
    IllegitCompleteScriptTermination,
    MissingBrowserState,
    NoTOTPSecretFound,
    ScriptTerminationException,
    SkyvernActionFailed,
    SkyvernHTTPException,
    StaleFrameSelectionError,
)
from skyvern.forge import app
from skyvern.forge.sdk.api import files as files_module
from skyvern.forge.sdk.artifact.manager import ArtifactManager
from skyvern.forge.sdk.artifact.models import Artifact
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.library.skyvern import Skyvern
from skyvern.library.skyvern_browser_page import SkyvernBrowserPage
from skyvern.services import script_service
from skyvern.services.script_reviewer_v3.skills.interact import _handler_live_get_dom
from skyvern.webeye import navigation as navigation_module
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.handler import ActionHandler
from skyvern.webeye.actions.responses import ActionAbort, ActionFailure, ActionSuccess
from skyvern.webeye.skycdp.facade.page import Frame as CdpFrame
from skyvern.webeye.utils.page import SkyvernFrame
from tests.unit._script_page_fakes import AiStub, ScrapedPageStub, build_navigation_page
from tests.unit._task_block_fakes import run_bound_browser_state
from tests.unit.conftest import CARD_SECRET_RUN_ID
from tests.unit.scoped_asyncio import ScopedAsyncio


class _KeyboardStub:
    async def press(self, *_args: object, **_kwargs: object) -> None:
        return None


class _PageStub:
    def __init__(self) -> None:
        self.url = "https://example.com"
        self.keyboard = _KeyboardStub()

    async def evaluate(self, *_args: object, **_kwargs: object) -> None:
        return None


def create_mock_page() -> _PageStub:
    return _PageStub()


def _make_script_page(scraped_page, ai) -> ScriptSkyvernPage:
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        return ScriptSkyvernPage(scraped_page=scraped_page, page=create_mock_page(), ai=ai)


class _SelectedEngineError(Exception):
    pass


class _SelectedEngineTimeout(_SelectedEngineError):
    pass


def _selected_engine():
    selection = MagicMock()
    selection.is_engine_timeout_error.side_effect = lambda exc: isinstance(exc, _SelectedEngineTimeout)
    return selection


@pytest.fixture(autouse=True)
def no_cached_action_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CACHED_ACTION_DELAY_SECONDS", 0)


@pytest.fixture
def mock_scraped_page():
    return ScrapedPageStub()


@pytest.fixture
def mock_ai():
    return AiStub()


@pytest.mark.asyncio
@pytest.mark.parametrize("page_type", [SkyvernPage, ScriptSkyvernPage])
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/loopback",
        "http://169.254.169.254/latest/meta-data",
    ],
)
async def test_page_navigation_rejects_internal_destination(page_type, url, mock_scraped_page, mock_ai):
    page, raw_page = build_navigation_page(page_type, mock_scraped_page, mock_ai)

    with pytest.raises(SkyvernHTTPException):
        await page.goto(url)

    raw_page.goto.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("page_type", [SkyvernPage, ScriptSkyvernPage])
async def test_page_navigation_accepts_public_destination(page_type, mock_scraped_page, mock_ai):
    page, raw_page = build_navigation_page(page_type, mock_scraped_page, mock_ai)

    await page.goto("https://93.184.216.34/path")

    raw_page.goto.assert_awaited_once()
    if page_type is ScriptSkyvernPage:
        mock_scraped_page._browser_state.record_navigation_result.assert_awaited_once_with(
            None,
            url="https://93.184.216.34/path",
        )


@pytest.mark.asyncio
async def test_script_page_reports_deferred_navigation_failure(mock_scraped_page, mock_ai):
    page, raw_page = build_navigation_page(ScriptSkyvernPage, mock_scraped_page, mock_ai)
    error = RuntimeError("net::ERR_INVALID_AUTH_CREDENTIALS")
    raw_page.goto = AsyncMock(side_effect=error)

    with pytest.raises(RuntimeError, match="ERR_INVALID_AUTH_CREDENTIALS"):
        await page.goto("https://93.184.216.34/path", max_retries=1)

    mock_scraped_page._browser_state.begin_navigation.assert_called_once_with()
    mock_scraped_page._browser_state.record_navigation_result.assert_awaited_once_with(error)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seam", "dispatches", "backoffs"),
    [
        ("native_close_during_goto", 1, 0),
        ("ordinary_navigation_error", 5, 4),
        ("native_close_during_backoff", 1, 1),
        ("lost_before_first_dispatch", 0, 0),
    ],
)
async def test_script_page_stops_retrying_navigation_after_native_browser_loss(
    seam: str, dispatches: int, backoffs: int, mock_ai, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skyvern.core.script_generations import script_skyvern_page as module

    browser_state, context = run_bound_browser_state("wr_script")
    context._skyvern_cdp_download_interceptor = None
    scraped_page = SimpleNamespace(_browser_state=browser_state)
    page, raw_page = build_navigation_page(ScriptSkyvernPage, scraped_page, mock_ai)

    async def goto(url: str, **_: object) -> None:
        if seam == "native_close_during_goto":
            browser_state._on_browser_context_closed(context)
            raise PlaywrightError("Target page, context or browser has been closed")
        raise PlaywrightError("Timeout 30000ms exceeded.")

    async def lose_browser_while_waiting(_: float) -> None:
        if seam == "native_close_during_backoff":
            browser_state._on_browser_context_closed(context)

    raw_page.goto = AsyncMock(side_effect=goto)
    backoff = AsyncMock(side_effect=lose_browser_while_waiting)
    monkeypatch.setattr(module, "asyncio", ScopedAsyncio(sleep=backoff))
    if seam == "lost_before_first_dispatch":
        browser_state._on_browser_context_closed(context)

    with pytest.raises(MissingBrowserState if seam == "lost_before_first_dispatch" else PlaywrightError) as error:
        await page.goto("https://93.184.216.34/path", max_retries=5)

    assert raw_page.goto.await_count == dispatches
    assert backoff.await_count == backoffs
    if seam == "native_close_during_backoff":
        assert "Timeout 30000ms exceeded." in str(error.value)


@pytest.mark.asyncio
async def test_script_service_goto_fallback_rejects_blocked_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "http://127.0.0.1/loopback"
    page = MagicMock()
    page.goto = AsyncMock()
    run_context = SimpleNamespace(page=page)
    monkeypatch.setattr(
        script_service,
        "_validate_and_get_output_parameter",
        AsyncMock(side_effect=RuntimeError("force fallback")),
    )
    monkeypatch.setattr(
        script_service.script_run_context_manager,
        "ensure_run_context",
        MagicMock(return_value=run_context),
    )

    with pytest.raises(SkyvernHTTPException):
        await script_service.goto(url)

    page.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_service_goto_fallback_accepts_permitted_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://93.184.216.34/path"
    page = MagicMock()
    page.goto = AsyncMock()
    run_context = SimpleNamespace(page=page)
    monkeypatch.setattr(
        script_service,
        "_validate_and_get_output_parameter",
        AsyncMock(side_effect=RuntimeError("force fallback")),
    )
    monkeypatch.setattr(
        script_service.script_run_context_manager,
        "ensure_run_context",
        MagicMock(return_value=run_context),
    )

    await script_service.goto(url)

    page.goto.assert_awaited_once_with(url)


@pytest.mark.asyncio
async def test_script_service_goto_fallback_rejects_rendered_blocked_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "{{ target }}"
    rendered_url = "http://127.0.0.1/loopback"
    page = MagicMock()
    page.goto = AsyncMock()
    run_context = SimpleNamespace(page=page)
    render_template = MagicMock(return_value=rendered_url)
    validate_fetch_url = MagicMock(wraps=script_service.validate_fetch_url)
    monkeypatch.setattr(
        script_service,
        "_validate_and_get_output_parameter",
        AsyncMock(side_effect=RuntimeError("force fallback")),
    )
    monkeypatch.setattr(script_service, "_render_template_with_label", render_template)
    monkeypatch.setattr(script_service, "validate_fetch_url", validate_fetch_url)
    monkeypatch.setattr(
        script_service.script_run_context_manager,
        "ensure_run_context",
        MagicMock(return_value=run_context),
    )

    with pytest.raises(SkyvernHTTPException):
        await script_service.goto(url)

    render_template.assert_called_once_with(url, None)
    validate_fetch_url.assert_called_once_with(rendered_url)
    page.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_service_goto_fallback_navigates_to_rendered_permitted_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "{{ target }}"
    rendered_url = "https://93.184.216.34/path"
    page = MagicMock()
    page.goto = AsyncMock()
    run_context = SimpleNamespace(page=page)
    render_template = MagicMock(return_value=rendered_url)
    monkeypatch.setattr(
        script_service,
        "_validate_and_get_output_parameter",
        AsyncMock(side_effect=RuntimeError("force fallback")),
    )
    monkeypatch.setattr(script_service, "_render_template_with_label", render_template)
    monkeypatch.setattr(
        script_service.script_run_context_manager,
        "ensure_run_context",
        MagicMock(return_value=run_context),
    )

    await script_service.goto(url)

    render_template.assert_called_once_with(url, None)
    page.goto.assert_awaited_once_with(rendered_url)


@pytest.mark.asyncio
async def test_wait_for_page_ready_before_action_calls_skyvern_frame(mock_scraped_page, mock_ai):
    """
    Test that _wait_for_page_ready_before_action correctly calls SkyvernFrame.

    This is a regression test for the bug in PR #8273 where self._page was used
    instead of self.page, causing AttributeError because SkyvernPage stores the
    Playwright page in self.page.
    """
    mock_page = create_mock_page()

    # Patch the Page base class to avoid Playwright internals
    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        # Create ScriptSkyvernPage instance
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        # Mock SkyvernFrame to verify it's called with self.page
        mock_skyvern_frame = MagicMock()
        mock_skyvern_frame.wait_for_page_ready = AsyncMock()

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
            return_value=mock_skyvern_frame,
        ) as mock_create_instance:
            await script_page._wait_for_page_ready_before_action()

            # Verify SkyvernFrame.create_instance was called exactly once
            mock_create_instance.assert_called_once()

            # Get the actual call argument
            call_kwargs = mock_create_instance.call_args.kwargs
            assert "frame" in call_kwargs, "create_instance should be called with frame argument"
            # The frame argument should be a MagicMock (the page object)
            assert call_kwargs["frame"] is not None, "frame should not be None"

            # Verify wait_for_page_ready was called with correct settings
            mock_skyvern_frame.wait_for_page_ready.assert_called_once_with(
                network_idle_timeout_ms=settings.PAGE_READY_NETWORK_IDLE_TIMEOUT_MS,
                loading_indicator_timeout_ms=settings.PAGE_READY_LOADING_INDICATOR_TIMEOUT_MS,
                dom_stable_ms=settings.PAGE_READY_DOM_STABLE_MS,
                dom_stability_timeout_ms=settings.PAGE_READY_DOM_STABILITY_TIMEOUT_MS,
            )


@pytest.mark.asyncio
async def test_wait_for_page_ready_before_action_handles_no_page(mock_scraped_page, mock_ai):
    """
    Test that _wait_for_page_ready_before_action returns early if self.page is None.
    """
    # Patch the Page base class to avoid Playwright internals
    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        # Create a mock page first, then set page to None after construction
        mock_page = create_mock_page()
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )
        # Simulate page being None (e.g., after page was closed)
        script_page.page = None

        # This should return early without raising an error
        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
        ) as mock_create_instance:
            await script_page._wait_for_page_ready_before_action()

            # SkyvernFrame.create_instance should NOT be called
            mock_create_instance.assert_not_called()


@pytest.mark.asyncio
async def test_wait_for_page_ready_before_action_catches_exceptions(mock_scraped_page, mock_ai):
    """
    Test that exceptions in _wait_for_page_ready_before_action are caught
    and don't block action execution.

    This verifies the defensive behavior - page readiness check failures
    should not prevent actions from executing.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        # Make SkyvernFrame.create_instance raise an exception
        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
            side_effect=Exception("Simulated page readiness error"),
        ):
            # Should NOT raise - exception should be caught
            await script_page._wait_for_page_ready_before_action()


@pytest.mark.asyncio
async def test_wait_for_page_ready_before_action_catches_wait_for_page_ready_exceptions(mock_scraped_page, mock_ai):
    """
    Test that exceptions from wait_for_page_ready are caught and logged.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        # Make wait_for_page_ready raise an exception
        mock_skyvern_frame = MagicMock()
        mock_skyvern_frame.wait_for_page_ready = AsyncMock(side_effect=TimeoutError("Page never became idle"))

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
            return_value=mock_skyvern_frame,
        ):
            # Should NOT raise - exception should be caught
            await script_page._wait_for_page_ready_before_action()


# =============================================================================
# Tests for _ensure_element_ids_on_page
# =============================================================================


@pytest.mark.asyncio
async def test_ensure_element_ids_skips_when_ids_exist(mock_scraped_page, mock_ai):
    """
    When unique_id attributes already exist on the page, build_tree_from_body
    should NOT be called (fast path).
    """
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(return_value=True)  # unique_ids exist

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
        ) as mock_create_instance:
            await script_page._ensure_element_ids_on_page()

            # Should NOT inject domUtils.js since IDs already exist
            mock_create_instance.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_element_ids_injects_when_ids_missing(mock_scraped_page, mock_ai):
    """
    When no unique_id attributes exist (after page navigation), should inject
    domUtils.js and call buildTreeFromBody to set them.
    """
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(return_value=False)  # no unique_ids

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        mock_skyvern_frame = MagicMock()
        mock_skyvern_frame.build_tree_from_body = AsyncMock(return_value=([], []))

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
            return_value=mock_skyvern_frame,
        ) as mock_create_instance:
            await script_page._ensure_element_ids_on_page()

            # Should inject domUtils.js
            mock_create_instance.assert_called_once()

            # Should build element tree
            mock_skyvern_frame.build_tree_from_body.assert_called_once_with(
                frame_name="main.frame",
                frame_index=0,
                timeout_ms=15000,
            )


@pytest.mark.asyncio
async def test_ensure_element_ids_handles_no_page(mock_scraped_page, mock_ai):
    """
    When self.page is None, should return early without error.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )
        script_page.page = None

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.SkyvernFrame.create_instance",
            new_callable=AsyncMock,
        ) as mock_create_instance:
            await script_page._ensure_element_ids_on_page()
            mock_create_instance.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_element_ids_catches_exceptions(mock_scraped_page, mock_ai):
    """
    Exceptions in _ensure_element_ids_on_page should be caught and not block
    action execution.
    """
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(side_effect=Exception("Page crashed"))

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        # Should NOT raise
        await script_page._ensure_element_ids_on_page()


# =============================================================================
# Tests for terminate()
# =============================================================================


@pytest.mark.asyncio
async def test_terminate_raises_script_termination_exception_without_context(mock_scraped_page, mock_ai):
    """
    When there is no SkyvernContext, terminate() should raise ScriptTerminationException
    with the error messages from the errors list.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        with patch(
            "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
            return_value=None,
        ):
            with pytest.raises(ScriptTerminationException, match="Terminate called: page not found"):
                await script_page.terminate(errors=["page not found"])


@pytest.mark.asyncio
async def test_solve_captcha_context_free_fallback_arms_lifecycle_scope(mock_scraped_page, mock_ai, monkeypatch):
    """The context-free solve_captcha fallback (no org/task/step) must arm the vendor solver lifecycle
    around auto_solve_captchas — enter, solve, exit — or a factory-created (solver-off) session never arms."""
    from skyvern.forge import app
    from tests.unit.conftest import ScopeRecordingAgentFunction

    agent_function = ScopeRecordingAgentFunction(auto_solve=True)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    script_page = _make_script_page(mock_scraped_page, mock_ai)

    with (
        patch(
            "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
            return_value=None,
        ),
        patch.object(script_page, "_wait_for_page_ready_before_action", new=AsyncMock()),
    ):
        await script_page.solve_captcha()

    assert agent_function.events == ["enter", "solve", "exit"]


@pytest.mark.asyncio
async def test_terminate_calls_handler_and_raises(mock_scraped_page, mock_ai):
    """
    When context, task, and step are available, terminate() should call
    handle_terminate_action and then raise ScriptTerminationException.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        mock_context = MagicMock()
        mock_context.organization_id = "org_123"
        mock_context.workflow_run_id = "wr_456"
        mock_context.task_id = "tsk_789"
        mock_context.step_id = "stp_012"
        mock_context.action_order = 0

        mock_task = MagicMock()
        mock_task.error_code_mapping = {"unavailable": "The requested item is unavailable"}
        mapped_error = UserDefinedError(
            error_code="unavailable", reasoning="The requested item is unavailable", confidence_float=1.0
        )

        async def classify(action, *_args):
            action.errors = [mapped_error]
            return [MagicMock(success=True)]

        mock_step = MagicMock()
        mock_step.order = 0

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=mock_context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_task",
                new_callable=AsyncMock,
                return_value=mock_task,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_step",
                new_callable=AsyncMock,
                return_value=mock_step,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.handle_terminate_action",
                new_callable=AsyncMock,
                side_effect=classify,
            ) as mock_handler,
        ):
            with pytest.raises(ScriptTerminationException, match="Terminate called: error1; error2") as raised:
                await script_page.terminate(errors=["error1", "error2"])

            assert raised.value.user_defined_errors == [mapped_error]

            # Verify handler was called with correct arguments
            mock_handler.assert_called_once()
            call_args = mock_handler.call_args
            action = call_args[0][0]
            assert action.organization_id == "org_123"
            assert action.workflow_run_id == "wr_456"
            assert action.task_id == "tsk_789"
            assert action.step_id == "stp_012"
            # Verify reasoning is set from errors for LLM extraction context
            assert action.reasoning == "error1; error2"


@pytest.mark.asyncio
async def test_terminate_raises_even_when_task_not_found(mock_scraped_page, mock_ai):
    """
    When context exists but task/step are not found in the database,
    terminate() should still raise ScriptTerminationException.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        mock_context = MagicMock()
        mock_context.organization_id = "org_123"
        mock_context.workflow_run_id = "wr_456"
        mock_context.task_id = "tsk_789"
        mock_context.step_id = "stp_012"

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=mock_context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_task",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_step",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.handle_terminate_action",
                new_callable=AsyncMock,
            ) as mock_handler,
        ):
            with pytest.raises(ScriptTerminationException, match="Terminate called: task failed"):
                await script_page.terminate(errors=["task failed"])

            # Handler should NOT be called when task/step not found
            mock_handler.assert_not_called()


@pytest.mark.asyncio
async def test_terminate_raises_even_when_handler_fails(mock_scraped_page, mock_ai):
    """
    When handle_terminate_action raises an exception (e.g., LLM call fails during
    extract_user_defined_errors), terminate() should still raise ScriptTerminationException
    so upstream workflow/service.py correctly marks the block as terminated.
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        mock_context = MagicMock()
        mock_context.organization_id = "org_123"
        mock_context.workflow_run_id = "wr_456"
        mock_context.task_id = "tsk_789"
        mock_context.step_id = "stp_012"
        mock_context.action_order = 0

        mock_task = MagicMock()
        mock_step = MagicMock()
        mock_step.order = 0

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=mock_context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_task",
                new_callable=AsyncMock,
                return_value=mock_task,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_step",
                new_callable=AsyncMock,
                return_value=mock_step,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.handle_terminate_action",
                new_callable=AsyncMock,
                side_effect=Exception("LLM call failed"),
            ) as mock_handler,
        ):
            # Should raise ScriptTerminationException, NOT the handler's Exception
            with pytest.raises(ScriptTerminationException, match="Terminate called: handler error"):
                await script_page.terminate(errors=["handler error"])

            mock_handler.assert_called_once()


@pytest.mark.asyncio
async def test_complete_raises_illegit_complete_subclass_when_handler_rejects(mock_scraped_page, mock_ai):
    """
    When handle_complete_action returns an ActionFailure (verifier rejected the
    completion), complete() must raise IllegitCompleteScriptTermination — the
    subclass — not the parent ScriptTerminationException. The script_service
    catch sites distinguish the two: subclass → BlockStatus.failed (fallback
    fires), parent → BlockStatus.terminated (no fallback).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        mock_context = MagicMock()
        mock_context.organization_id = "org_123"
        mock_context.workflow_run_id = "wr_456"
        mock_context.task_id = "tsk_789"
        mock_context.step_id = "stp_012"
        mock_context.action_order = 0
        mock_context.skip_complete_verification = False
        mock_context.code_version = 1
        mock_context.is_static_script = False
        mock_context.script_mode = False

        mock_task = MagicMock()
        mock_step = MagicMock()
        mock_step.order = 0

        rejected_result = MagicMock(success=False)
        rejected_result.exception_message = (
            "Illegit complete, data={'error': 'Goal not achieved — page still on landing'}"
        )

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=mock_context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_task",
                new_callable=AsyncMock,
                return_value=mock_task,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.tasks.get_step",
                new_callable=AsyncMock,
                return_value=mock_step,
            ),
            patch.object(
                ScriptSkyvernPage,
                "_update_step_output_before_complete",
                new_callable=AsyncMock,
            ),
            patch.object(
                ScriptSkyvernPage,
                "_create_final_screenshot",
                new_callable=AsyncMock,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.handle_complete_action",
                new_callable=AsyncMock,
                return_value=[rejected_result],
            ),
        ):
            # The subclass is what the catch sites in script_service.py key off of
            # to record BlockStatus.failed (so AI fallback fires). If complete()
            # regresses to raising plain ScriptTerminationException, the parent
            # arm catches it and the block is recorded as terminated — no
            # fallback fires for what is genuinely a failure.
            with pytest.raises(IllegitCompleteScriptTermination, match="Illegit complete"):
                await script_page.complete()


# =============================================================================
# Tests for fill() proactive upgrade when value=None + prompt
# =============================================================================


@pytest.mark.asyncio
async def test_fill_value_none_with_prompt_upgrades_to_proactive(mock_scraped_page, mock_ai):
    """
    When fill() is called with value=None and a prompt but ai != 'proactive',
    it should upgrade ai to 'proactive' and delegate to _input_text instead of
    returning "" (the old silent no-op behavior).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        # Mock _input_text to capture the call
        script_page._input_text = AsyncMock(return_value="filled_value")

        result = await script_page.fill(
            selector="#email",
            value=None,
            prompt="Fill the email address field",
            ai="fallback",
        )

        # Should NOT return "" — should delegate to _input_text
        assert result == "filled_value"
        script_page._input_text.assert_called_once()
        call_kwargs = script_page._input_text.call_args.kwargs
        assert call_kwargs["ai"] == "proactive"


@pytest.mark.asyncio
async def test_fill_value_none_no_prompt_still_skips(mock_scraped_page, mock_ai):
    """
    When fill() is called with value=None and NO prompt and ai != 'proactive',
    it should still return "" (skip the fill).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._input_text = AsyncMock(return_value="should_not_reach")

        result = await script_page.fill(
            selector="#email",
            value=None,
            ai="fallback",
        )

        assert result == ""
        script_page._input_text.assert_not_called()


@pytest.mark.asyncio
async def test_fill_value_none_proactive_unchanged(mock_scraped_page, mock_ai):
    """
    When fill() is called with value=None and ai='proactive', it should
    proceed as before (not return early, delegate to _input_text).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._input_text = AsyncMock(return_value="ai_value")

        result = await script_page.fill(
            selector="#email",
            value=None,
            prompt="Fill the email",
            ai="proactive",
        )

        assert result == "ai_value"
        script_page._input_text.assert_called_once()


class _FillablePageStub(_PageStub):
    """A page with one field that records what the script does to it, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.input_type = "text"
        self.field = MagicMock()
        self.field.wait_for = AsyncMock()

        async def evaluate(script: str, *_args: Any, **_kwargs: Any) -> bool | None:
            if script == page_utils._IS_PASSWORD_INPUT_SCRIPT:
                return self.input_type == "password"
            self.events.append("mask")
            return None

        self.field.evaluate = evaluate
        self.field.fill = AsyncMock(side_effect=lambda *_args, **_kwargs: self.events.append("fill"))

    def locator(self, _selector: str) -> SimpleNamespace:
        return SimpleNamespace(first=self.field)


class _LateFieldPageStub(_FillablePageStub):
    """A field that renders only once something waits for it, so both bounded mask attempts find nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.rendered = False

        async def wait_for(**_kwargs: Any) -> None:
            self.rendered = True

        async def evaluate(*_args: Any, **_kwargs: Any) -> None:
            if not self.rendered:
                raise PlaywrightTimeoutError("waiting for the field")
            self.events.append("mask")

        self.field.wait_for = wait_for
        self.field.evaluate = evaluate


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["_input_text", "fill_autocomplete"])
async def test_cached_card_fill_masks_a_field_that_renders_late(
    card_secret_run: dict[str, str], mock_scraped_page, mock_ai, entry: str
) -> None:
    """A card field that renders after both bounded mask attempts, but within the write's own wait, must still be
    masked before the write reaches it."""
    page = _LateFieldPageStub()
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(scraped_page=mock_scraped_page, page=page, ai=mock_ai)
    script_page._do_autocomplete = AsyncMock(side_effect=lambda **_kwargs: page.events.append("fill"))

    with skyvern_context.scoped(SkyvernContext(workflow_run_id=CARD_SECRET_RUN_ID)):
        if entry == "_input_text":
            await script_page._input_text("#card", card_secret_run["card_number"], _skip_element_prep=True)
        else:
            await script_page.fill_autocomplete(selector="#card", value=card_secret_run["card_number"])

    assert page.events == ["mask", "fill"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "mask_secrets", "input_type", "events"),
    [
        pytest.param("card_number", False, "text", ["mask", "fill"], id="card-data-without-mask-secrets"),
        pytest.param("card_holder_name", False, "text", ["fill"], id="credential-without-mask-secrets"),
        pytest.param("card_holder_name", True, "text", ["mask", "fill"], id="credential-with-mask-secrets"),
        pytest.param("card_holder_name", True, "password", ["fill"], id="credential-in-a-password-box"),
        pytest.param("secret_parameter", False, "text", ["fill"], id="secret-parameter-without-mask-secrets"),
        pytest.param("secret_parameter", True, "text", ["mask", "fill"], id="secret-parameter-with-mask-secrets"),
        pytest.param("code_digit", False, "text", ["fill"], id="code-digit-without-mask-secrets"),
        pytest.param("code_digit", True, "text", ["mask", "fill"], id="code-digit-with-mask-secrets"),
        pytest.param("plain", True, "text", ["fill"], id="plain-text-with-mask-secrets"),
        pytest.param("code_without_ai", True, "text", ["mask", "fill"], id="code-without-ai-with-mask-secrets"),
        pytest.param("code_direct", True, "text", ["mask", "fill"], id="code-direct-with-mask-secrets"),
        pytest.param("code_direct", False, "text", ["fill"], id="code-direct-without-mask-secrets"),
    ],
)
async def test_cached_fill_masks_typed_secrets_before_writing_them(
    card_secret_run: dict[str, str],
    mock_scraped_page,
    mock_ai,
    field: str,
    mask_secrets: bool,
    input_type: str,
    events: list[str],
) -> None:
    """A cached script fills by selector without the action handler and stores a screenshot right after, so
    the fill itself masks card data always, and under Mask Secrets what the step engine masks, minus password boxes."""
    run_context = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts[CARD_SECRET_RUN_ID]
    run_context.mask_secrets = mask_secrets
    values = {
        **card_secret_run,
        "secret_parameter": run_context.register_secret_value("sk-test-parameter-value"),
        "code_digit": ResolvedSensitiveValue("7"),
        "plain": "Springfield",
    }
    page = _FillablePageStub()
    page.input_type = input_type
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(scraped_page=mock_scraped_page, page=page, ai=mock_ai)

    code_placeholder = "placeholder_AbCd_totp"
    script_page._resolve_totp_placeholder_or_raise = AsyncMock(
        side_effect=lambda value, **_kwargs: "654321" if value == code_placeholder else value
    )

    with skyvern_context.scoped(SkyvernContext(workflow_run_id=CARD_SECRET_RUN_ID)):
        if field == "code_without_ai":
            await script_page._input_text("#field", code_placeholder, ai=None, _skip_element_prep=True)
        elif field == "code_direct":
            await script_page.fill("#field", code_placeholder, mode="direct")
        else:
            await script_page._input_text("#field", values[field], _skip_element_prep=True)

    assert page.events == events


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["_input_text", "fill_autocomplete"])
async def test_cached_fill_fallback_gets_the_card_placeholder_not_the_card_number(
    card_secret_run: dict[str, str], mock_scraped_page, mock_ai, entry: str
) -> None:
    """When the cached selector fails, the AI fallback puts the value in an LLM payload and types the model's
    answer. Handed the resolved number, the handler sees no placeholder and types the card unmasked."""
    placeholder = card_secret_run["card_number"]
    page = _FillablePageStub()
    page.field.fill = AsyncMock(side_effect=RuntimeError("the field re-mounted"))
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(scraped_page=mock_scraped_page, page=page, ai=mock_ai)
    script_page._do_autocomplete = AsyncMock(side_effect=RuntimeError("the field re-mounted"))
    script_page._ai.ai_input_text = AsyncMock(return_value="filled")

    with skyvern_context.scoped(SkyvernContext(workflow_run_id=CARD_SECRET_RUN_ID)):
        if entry == "_input_text":
            await script_page._input_text(
                "#card", placeholder, intention="Fill the card number", _skip_element_prep=True
            )
        else:
            await script_page.fill_autocomplete(selector="#card", value=placeholder, prompt="Fill the card number")

    fallback = script_page._ai.ai_input_text.await_args.kwargs
    assert fallback["value"] == placeholder
    assert fallback["value_is_sensitive"] is True
    assert "4111111111111111" not in repr(fallback)


@pytest.mark.asyncio
async def test_cached_fill_fallback_takes_a_non_string_value(
    card_secret_run: dict[str, str], mock_scraped_page, mock_ai
) -> None:
    """A script can pass a number from its parameters; the card check on the way to the fallback must not raise."""
    page = _FillablePageStub()
    page.field.fill = AsyncMock(side_effect=RuntimeError("the field re-mounted"))
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(scraped_page=mock_scraped_page, page=page, ai=mock_ai)
    script_page._ai.ai_input_text = AsyncMock(return_value="filled")

    with skyvern_context.scoped(SkyvernContext(workflow_run_id=CARD_SECRET_RUN_ID)):
        await script_page._input_text("#qty", 5, intention="Set the quantity", _skip_element_prep=True)

    assert script_page._ai.ai_input_text.await_args.kwargs["value"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["_input_text", "fill_autocomplete"])
async def test_cached_fill_fallback_keeps_a_polled_otp_code(mock_scraped_page, mock_ai, entry: str) -> None:
    """A value the selector path swapped for an externally polled code has no placeholder to resolve again, so
    the fallback must still receive the code itself."""
    script_page = _make_script_page(mock_scraped_page, mock_ai)
    script_page.get_actual_value = AsyncMock(return_value="654321")
    script_page._wait_for_selector_with_retry = AsyncMock(side_effect=RuntimeError("the field re-mounted"))
    script_page._do_autocomplete = AsyncMock(side_effect=RuntimeError("the field re-mounted"))
    script_page._ai.ai_input_text = AsyncMock(return_value="filled")

    if entry == "_input_text":
        await script_page._input_text("#otp", "code", intention="Enter the code", totp_identifier="user@example.com")
    else:
        await script_page.fill_autocomplete(
            selector="#otp", value="code", prompt="Enter the code", totp_identifier="user@example.com"
        )

    assert script_page._ai.ai_input_text.await_args.kwargs["value"] == "654321"


@pytest.mark.asyncio
async def test_ai_fill_fallback_redacts_the_card_number_its_placeholder_stands_for(
    card_secret_run: dict[str, str], mock_scraped_page
) -> None:
    """The fallback receives a placeholder, but the number may already be on the page: the v3 mid-run reviewer
    reads that page and the stored episode records it, so both must redact the resolved value."""
    placeholder = card_secret_run["card_number"]
    page = MagicMock(url="https://pay.example.com")
    page.evaluate = AsyncMock(return_value='<input id="card" value="4111111111111111">')
    page_ai = RealSkyvernPageAi(mock_scraped_page, page)
    page_ai._refresh_scraped_page = AsyncMock()
    page_ai._record_element_fallback_episode = AsyncMock()
    reviewer_dom_reads: list[Any] = []

    async def review_in_flight(failure_context: Any) -> Any:
        reviewer_dom_reads.append(await _handler_live_get_dom({"selector": "#card"}, failure_context))
        return SimpleNamespace(decision=SimpleNamespace(is_midrun_class_a=lambda: False))

    module = "skyvern.core.script_generations.real_skyvern_page_ai"
    with (
        patch(f"{module}.is_v3_cohort", AsyncMock(return_value=True)),
        patch(f"{module}.v3_review_in_flight", review_in_flight),
        patch(f"{module}._get_element_id_by_selector", AsyncMock(return_value="CARD")),
        patch(
            f"{module}._resolve_assist_llm_handler",
            AsyncMock(return_value=AsyncMock(return_value={"answer": placeholder})),
        ),
        patch(f"{module}.handle_input_text_action_direct", AsyncMock(return_value=[ActionSuccess()])),
        skyvern_context.scoped(
            SkyvernContext(
                workflow_run_id=CARD_SECRET_RUN_ID,
                workflow_permanent_id="wpid_card",
                organization_id="o_card",
                task_id="tsk_card",
                step_id="stp_card",
                code_version=2,
            )
        ),
    ):
        await page_ai.ai_input_text(
            selector="#card",
            value=placeholder,
            intention="Fill the card number",
            failed_selector="#card",
            value_is_sensitive=True,
        )

    assert "4111111111111111" not in reviewer_dom_reads[0].data["html"]
    assert page_ai._record_element_fallback_episode.await_args.kwargs["sensitive_value"] == "4111111111111111"


# =============================================================================
# Tests for fill_autocomplete() proactive upgrade when value=None + prompt
# =============================================================================


@pytest.mark.asyncio
async def test_fill_autocomplete_value_none_with_prompt_upgrades_to_proactive(mock_scraped_page, mock_ai):
    """
    When fill_autocomplete() is called with value=None and a prompt but ai != 'proactive',
    it should upgrade ai to 'proactive' and delegate to ai_input_text instead of
    returning "" (the old silent no-op behavior).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._ai.ai_input_text = AsyncMock(return_value="filled_value")

        result = await script_page.fill_autocomplete(
            selector="#city",
            value=None,
            prompt="Fill the city field",
            ai="fallback",
        )

        assert result == "filled_value"
        script_page._ai.ai_input_text.assert_called_once()


@pytest.mark.asyncio
async def test_fill_autocomplete_value_none_no_prompt_still_skips(mock_scraped_page, mock_ai):
    """
    When fill_autocomplete() is called with value=None and NO prompt and ai != 'proactive',
    it should still return "" (skip the fill).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._ai.ai_input_text = AsyncMock(return_value="should_not_reach")

        result = await script_page.fill_autocomplete(
            selector="#city",
            value=None,
            ai="fallback",
        )

        assert result == ""
        script_page._ai.ai_input_text.assert_not_called()


@pytest.mark.asyncio
async def test_fill_autocomplete_value_none_proactive_unchanged(mock_scraped_page, mock_ai):
    """
    When fill_autocomplete() is called with value=None and ai='proactive', it should
    proceed as before (delegate to ai_input_text).
    """
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._ai.ai_input_text = AsyncMock(return_value="ai_value")

        result = await script_page.fill_autocomplete(
            selector="#city",
            value=None,
            prompt="Fill the city",
            ai="proactive",
        )

        assert result == "ai_value"
        script_page._ai.ai_input_text.assert_called_once()


@pytest.mark.asyncio
async def test_fill_autocomplete_does_not_fall_back_to_unresolved_totp_placeholder(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(side_effect=NoTOTPSecretFound())
        script_page._do_autocomplete = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page.fill_autocomplete(
                selector="#otp",
                value="placeholder_AbCd_totp",
                ai="fallback",
            )

        script_page._do_autocomplete.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_autocomplete_rejects_raw_totp_placeholder_after_resolution(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="placeholder_AbCd_totp")
        script_page._do_autocomplete = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page.fill_autocomplete(
                selector="#otp",
                value="placeholder_AbCd_totp",
                ai="fallback",
            )

        script_page._do_autocomplete.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_autocomplete_proactive_rejects_raw_totp_placeholder_before_ai(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="placeholder_AbCd_totp")
        script_page._ai.ai_input_text = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page.fill_autocomplete(
                selector="#otp",
                value="placeholder_AbCd_totp",
                prompt="Enter the verification code",
                ai="proactive",
            )

        script_page._ai.ai_input_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_fill_autocomplete_proactive_validates_totp_without_exposing_code_to_ai(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="654321")
        script_page._ai.ai_input_text = AsyncMock(return_value="654321")

        result = await script_page.fill_autocomplete(
            selector="#otp",
            value="placeholder_AbCd_totp",
            prompt="Enter the verification code",
            ai="proactive",
        )

        assert result == "654321"
        assert script_page._ai.ai_input_text.await_args.kwargs["value"] == "placeholder_AbCd_totp"
        assert "654321" not in script_page._ai.ai_input_text.await_args.kwargs.values()


@pytest.mark.asyncio
async def test_fill_autocomplete_secret_failure_is_sanitized(mock_scraped_page, mock_ai) -> None:
    sentinel_secret = "sentinel-secret-SKY-13079"
    script_page = _make_script_page(mock_scraped_page, mock_ai)
    script_page._is_secret_reference = MagicMock(return_value=sentinel_secret != "1")
    script_page.get_actual_value = AsyncMock(return_value=sentinel_secret)
    script_page._do_autocomplete = AsyncMock(side_effect=RuntimeError(f"failed for {sentinel_secret}"))
    script_page._ai.ai_input_text = AsyncMock(return_value="fallback complete")
    with patch("skyvern.core.script_generations.skyvern_page.LOG.info") as info:
        await script_page.fill_autocomplete(
            selector="#secret",
            value=sentinel_secret,
            prompt="Fill the secret-bearing field",
        )
    assert script_page._ai.ai_input_text.await_args.kwargs["value_is_sensitive"] is True
    assert sentinel_secret not in repr(info.call_args_list)
    with pytest.raises(SkyvernActionFailed) as exc_info:
        await script_page.fill_autocomplete(selector="#secret", value=sentinel_secret)
    assert sentinel_secret not in str(exc_info.value)
    assert exc_info.value.__context__ is None


@pytest.mark.asyncio
async def test_input_text_does_not_send_unresolved_totp_placeholder_to_ai_fallback(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(side_effect=NoTOTPSecretFound())
        script_page._ai.ai_input_text = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page._input_text(
                selector="#otp",
                value="placeholder_AbCd_totp",
                ai="fallback",
                intention="Enter the verification code",
            )

        script_page._ai.ai_input_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sentinel_secret", ["sentinel-secret-SKY-13079", ResolvedSensitiveValue("1")])
async def test_input_text_secret_failure_is_sanitized(mock_scraped_page, mock_ai, sentinel_secret) -> None:
    script_page = _make_script_page(mock_scraped_page, mock_ai)
    script_page._is_secret_reference = MagicMock(return_value=len(sentinel_secret) > 1)
    script_page.get_actual_value = AsyncMock(return_value=sentinel_secret)
    script_page._wait_for_selector_with_retry = AsyncMock(
        side_effect=RuntimeError(f"selector failed after resolving {sentinel_secret}")
    )
    script_page._ai.ai_input_text = AsyncMock(return_value="fallback complete")
    with patch("skyvern.core.script_generations.skyvern_page.LOG.warning") as warning:
        result = await script_page._input_text(
            selector=f"[data-secret='{sentinel_secret}']",
            value=sentinel_secret,
            ai="fallback",
            intention="Fill the secret-bearing field",
        )
    assert result == "fallback complete"
    assert script_page._ai.ai_input_text.await_args.kwargs["value_is_sensitive"] is True
    assert sentinel_secret not in repr(warning.call_args)


@pytest.mark.asyncio
async def test_input_text_selector_failure_redacts_resolved_value_from_raised_exception(
    mock_scraped_page,
    mock_ai,
) -> None:
    sentinel_secret = "sentinel-secret-SKY-13079"
    script_page = _make_script_page(mock_scraped_page, mock_ai)
    script_page.get_actual_value = AsyncMock(return_value=sentinel_secret)
    script_page._wait_for_selector_with_retry = AsyncMock(
        side_effect=RuntimeError(f"selector failed after resolving {sentinel_secret}")
    )

    with pytest.raises(SkyvernActionFailed) as exc_info:
        await script_page._input_text(
            selector="#secret",
            value="secret_parameter",
            ai="fallback",
        )

    assert sentinel_secret not in str(exc_info.value) and "[REDACTED_SECRET]" in str(exc_info.value)
    assert exc_info.value.__context__ is None
    script_page._is_secret_reference = MagicMock(return_value=False)
    script_page.get_actual_value = AsyncMock(return_value="0")
    script_page._wait_for_selector_with_retry = AsyncMock(side_effect=RuntimeError("Timeout 3000ms exceeded"))
    with pytest.raises(SkyvernActionFailed) as ordinary_exc:
        await script_page._input_text(selector="#ordinary", value="0", ai="fallback")
    assert str(ordinary_exc.value) == "Timeout 3000ms exceeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("sentinel_secret", ["sentinel-secret-SKY-13079", "sentinel-sécrét-SKY-13079"])
async def test_fallback_episode_redacts_sensitive_metadata(sentinel_secret: str) -> None:
    page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
    page_ai.page = SimpleNamespace(url=f"https://example.com/{sentinel_secret}")
    page_ai.current_label = "Login"
    context = SimpleNamespace(
        code_version=2,
        organization_id="org_1",
        workflow_permanent_id="wpid_1",
        workflow_run_id="wr_1",
        script_revision_id="rev_1",
    )
    with patch("skyvern.core.script_generations.real_skyvern_page_ai.app.DATABASE.scripts") as scripts:
        scripts.create_fallback_episode = AsyncMock()
        await page_ai._record_element_fallback_episode(
            context=context,
            action_type="fill",
            failed_selector=f"[data-secret='{sentinel_secret}']",
            intention=f"Fill {sentinel_secret}",
            action=SimpleNamespace(reasoning=f"Resolved {sentinel_secret}"),
            sensitive_value=sentinel_secret,
        )
    assert sentinel_secret not in repr(scripts.create_fallback_episode.await_args)
    persisted = scripts.create_fallback_episode.await_args.kwargs
    assert persisted["agent_actions"]["reasoning"] == "Resolved [REDACTED_SECRET]"


def _episode_recorder_context() -> SimpleNamespace:
    return SimpleNamespace(
        code_version=2,
        organization_id="org_1",
        workflow_permanent_id="wpid_1",
        workflow_run_id="wr_1",
        script_revision_id="rev_1",
    )


def _episode_recorder_action() -> SimpleNamespace:
    return SimpleNamespace(
        element_id="el_1",
        reasoning="the agreement box needed checking",
        get_xpath=lambda: "//input[@id='agree']",
        skyvern_element_data={
            "tagName": "input",
            "text": "I agree",
            "attributes": {"id": "agree", "type": "checkbox", "name": "agree"},
        },
    )


@pytest.mark.asyncio
async def test_setup_performed_episode_omits_selector_suggestions() -> None:
    # SKY-14052: the cached script's selector path is a raw Playwright click that never runs the
    # click setup. Handing the reviewer a selector for an action the setup performed would let it
    # bake a raw click that drops the setup semantics and re-toggles the control.
    page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
    page_ai.page = SimpleNamespace(url="https://example.com/form")
    page_ai.current_label = "Agreements"

    with patch("skyvern.core.script_generations.real_skyvern_page_ai.app.DATABASE.scripts") as scripts:
        scripts.create_fallback_episode = AsyncMock()
        await page_ai._record_element_fallback_episode(
            context=_episode_recorder_context(),
            action_type="click",
            failed_selector="#stale-agree",
            intention="check the agreement box",
            action=_episode_recorder_action(),
            setup_performed=True,
        )

    persisted = scripts.create_fallback_episode.await_args.kwargs["agent_actions"]
    assert persisted["setup_performed"] is True
    assert "css_suggestion" not in persisted
    assert "selector_options" not in persisted
    # The element identity still reaches the reviewer so it can tell a wrong target from a stale one.
    assert persisted["element_tag"] == "input"
    assert persisted["all_attributes"]["id"] == "agree"


@pytest.mark.asyncio
async def test_ordinary_episode_still_carries_selector_suggestions() -> None:
    page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
    page_ai.page = SimpleNamespace(url="https://example.com/form")
    page_ai.current_label = "Agreements"

    with patch("skyvern.core.script_generations.real_skyvern_page_ai.app.DATABASE.scripts") as scripts:
        scripts.create_fallback_episode = AsyncMock()
        await page_ai._record_element_fallback_episode(
            context=_episode_recorder_context(),
            action_type="click",
            failed_selector="#stale-agree",
            intention="check the agreement box",
            action=_episode_recorder_action(),
        )

    persisted = scripts.create_fallback_episode.await_args.kwargs["agent_actions"]
    assert "setup_performed" not in persisted
    assert persisted["css_suggestion"]


@pytest.mark.asyncio
async def test_input_text_regenerates_totp_after_selector_preparation(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        events: list[str] = []
        generated_codes = iter(("123456", "654321"))
        script_page.get_actual_value = AsyncMock(
            side_effect=lambda *_args, **_kwargs: events.append("generate") or next(generated_codes)
        )
        locator = MagicMock()
        locator.fill = AsyncMock(side_effect=lambda value, **_kwargs: events.append(f"fill:{value}"))
        script_page._wait_for_selector_with_retry = AsyncMock(
            side_effect=lambda *_args, **_kwargs: events.append("selector") or locator
        )
        script_page._prepare_element = AsyncMock(side_effect=lambda *_args, **_kwargs: events.append("prepare"))

        result = await script_page._input_text(
            selector="#otp",
            value="placeholder_AbCd_totp",
            ai="fallback",
        )

        assert result == "placeholder_AbCd_totp"
        assert events == ["generate", "selector", "prepare", "generate", "fill:654321"]
        locator.fill.assert_awaited_once_with("654321", timeout=settings.BROWSER_ACTION_TIMEOUT_MS)


@pytest.mark.asyncio
async def test_fill_from_mapping_keeps_totp_placeholder_out_of_ai_prompt(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page._resolve_totp_placeholder_or_raise = AsyncMock(return_value="654321")
        script_page.fill = AsyncMock(side_effect=(RuntimeError("selector fill failed"), "placeholder_AbCd_totp"))

        await script_page.fill_from_mapping(
            form_fields=[{"selector": "#otp", "type": "text", "tag": "input", "label": "Verification code"}],
            mapping={0: "placeholder_AbCd_totp"},
        )

        script_page._resolve_totp_placeholder_or_raise.assert_not_awaited()
        assert script_page.fill.await_count == 2
        first_fill = script_page.fill.await_args_list[0].kwargs
        fallback_fill = script_page.fill.await_args_list[1].kwargs
        assert first_fill == {"selector": "#otp", "value": "placeholder_AbCd_totp", "ai": None}
        assert fallback_fill["value"] == "placeholder_AbCd_totp"
        assert fallback_fill["ai"] == "fallback"
        assert "654321" not in str(fallback_fill)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fill_side_effect, expected_fill_count",
    [
        ((NoTOTPSecretFound(),), 1),
        ((RuntimeError("selector fill failed"), NoTOTPSecretFound()), 2),
    ],
)
async def test_fill_from_mapping_propagates_totp_resolution_failures(
    mock_scraped_page,
    mock_ai,
    fill_side_effect,
    expected_fill_count,
):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.fill = AsyncMock(side_effect=fill_side_effect)

        with pytest.raises(NoTOTPSecretFound):
            await script_page.fill_from_mapping(
                form_fields=[{"selector": "#otp", "type": "text", "tag": "input", "label": "Verification code"}],
                mapping={0: "placeholder_AbCd_totp"},
            )

        assert script_page.fill.await_count == expected_fill_count


@pytest.mark.asyncio
async def test_input_text_rejects_raw_totp_placeholder_after_resolution(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="placeholder_AbCd_totp")
        script_page._ai.ai_input_text = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page._input_text(
                selector="#otp",
                value="placeholder_AbCd_totp",
                ai="fallback",
                intention="Enter the verification code",
            )

        script_page._ai.ai_input_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ai", [None, "proactive"])
async def test_input_text_rejects_raw_totp_placeholder_in_nonfallback_modes(mock_scraped_page, mock_ai, ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="placeholder_AbCd_totp")
        script_page._ai.ai_input_text = AsyncMock(return_value="placeholder_AbCd_totp")

        with pytest.raises(NoTOTPSecretFound):
            await script_page._input_text(
                selector="#otp",
                value="placeholder_AbCd_totp",
                ai=ai,
                intention="Enter the verification code",
            )

        script_page._ai.ai_input_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_input_text_proactive_validates_totp_without_exposing_code_to_ai(mock_scraped_page, mock_ai):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value="654321")
        script_page._ai.ai_input_text = AsyncMock(return_value="654321")

        result = await script_page._input_text(
            selector="#otp",
            value="placeholder_AbCd_totp",
            ai="proactive",
            intention="Enter the verification code",
        )

        assert result == "654321"
        assert script_page._ai.ai_input_text.await_args.kwargs["value"] == "placeholder_AbCd_totp"
        assert "654321" not in script_page._ai.ai_input_text.await_args.kwargs.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["OP_TOTP", "BW_TOTP", "AZ_TOTP"])
async def test_input_text_rejects_raw_totp_markers_in_direct_mode(mock_scraped_page, mock_ai, marker):
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        script_page.get_actual_value = AsyncMock(return_value=marker)

        with pytest.raises(NoTOTPSecretFound):
            await script_page._input_text(selector="#otp", value=marker, ai=None)


@pytest.mark.asyncio
async def test_real_page_ai_rejects_raw_totp_placeholder_before_fallback() -> None:
    page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
    page_ai.scraped_page = SimpleNamespace(_browser_state=None)
    page_ai._maybe_run_v3_midrun = AsyncMock(return_value=(None, False))

    with (
        patch(
            "skyvern.core.script_generations.real_skyvern_page_ai.skyvern_context.ensure_context",
            return_value=SimpleNamespace(
                organization_id=None,
                task_id=None,
                step_id=None,
                workflow_run_id=None,
            ),
        ),
        pytest.raises(NoTOTPSecretFound),
    ):
        await page_ai.ai_input_text(
            selector="#otp",
            value="placeholder_AbCd_totp",
            intention="",
            failed_selector="#stale-otp",
        )

    page_ai._maybe_run_v3_midrun.assert_not_awaited()


# =============================================================================
# Tests for wait() — timeout_ms support
# =============================================================================


def _get_wait_inner_fn():
    """Extract the inner wait function from the action_wrap closure.

    action_wrap replaces the method with a wrapper. The original function
    is stored in the closure as the 'fn' free variable.
    """
    from skyvern.core.script_generations.skyvern_page import SkyvernPage

    wrapper = SkyvernPage.wait
    # closure vars are ('action', 'fn') per action_wrap implementation
    for var_name, cell in zip(wrapper.__code__.co_freevars, wrapper.__closure__):
        if var_name == "fn":
            return cell.cell_contents
    raise RuntimeError("Could not extract inner wait function from action_wrap closure")


class TestWaitMethod:
    """Tests for SkyvernPage.wait() accepting both seconds= and timeout_ms=.

    The script reviewer prompt documents the API as page.wait(timeout_ms=5000),
    but the original implementation only accepted wait(seconds=5). This mismatch
    caused every LLM-generated wait call to raise TypeError at runtime, silently
    triggering agent fallback instead of actually waiting.
    """

    @pytest.mark.asyncio
    async def test_wait_with_seconds_kwarg(self):
        """wait(seconds=0.05) should sleep for ~0.05 seconds."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None, seconds=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.04, f"Expected ~0.05s sleep, got {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_wait_with_seconds_positional(self):
        """wait(0.05) should sleep for ~0.05 seconds (positional arg)."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None, 0.05)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.04, f"Expected ~0.05s sleep, got {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_wait_with_timeout_ms_kwarg(self):
        """wait(timeout_ms=50) should sleep for ~0.05 seconds."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None, timeout_ms=50)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.04, f"Expected ~0.05s sleep, got {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_wait_with_timeout_ms_converts_correctly(self):
        """wait(timeout_ms=100) should sleep ~0.1s, not 100 seconds."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None, timeout_ms=100)
        elapsed = time.monotonic() - t0
        assert 0.08 <= elapsed <= 0.5, f"Expected ~0.1s, got {elapsed:.3f}s — ms→s conversion may be wrong"

    @pytest.mark.asyncio
    async def test_wait_seconds_takes_precedence_over_timeout_ms(self):
        """When both seconds= and timeout_ms= are provided, seconds= wins."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None, seconds=0.05, timeout_ms=10000)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"seconds= should take precedence, but waited {elapsed:.3f}s"

    @pytest.mark.asyncio
    async def test_wait_no_args_returns_immediately(self):
        """wait() with no args should return immediately (sleep 0)."""
        fn = _get_wait_inner_fn()
        t0 = time.monotonic()
        await fn(None)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.1, f"Expected immediate return, got {elapsed:.3f}s"

    def test_wait_signature_allows_timeout_ms(self):
        """The inner wait function must accept timeout_ms via **kwargs without TypeError.

        This is the core regression test: the old signature was wait(self, seconds: float, **kwargs)
        where seconds was required. Calling wait(timeout_ms=5000) raised TypeError because
        seconds had no default. The fix makes seconds optional (default None).
        """
        fn = _get_wait_inner_fn()
        sig = inspect.signature(fn)
        seconds_param = sig.parameters.get("seconds")
        assert seconds_param is not None, "wait() should have a 'seconds' parameter"
        assert seconds_param.default is None, (
            f"seconds should default to None so timeout_ms can be used instead, got default={seconds_param.default}"
        )


class TestActionSubclassPersistence:
    """Regression for SKY-9513: cached script execution must persist the correct
    Action subclass with subclass-specific fields populated.

    Before the fix, `_create_action_and_result_after_execution` constructed a
    base `Action(...)` for every action type, silently dropping fields like
    MoveAction.x/y and ScrollAction.scroll_x/scroll_y. After the fix, the
    function dispatches via `ACTION_TYPE_TO_CLASS` and pulls subclass fields
    from kwargs.
    """

    @staticmethod
    def _build_script_page(mock_scraped_page, mock_ai):
        from skyvern.core.script_generations.script_skyvern_page import ScriptSkyvernPage

        with patch(
            "skyvern.core.script_generations.skyvern_page.Page.__init__",
            return_value=None,
        ):
            return ScriptSkyvernPage(
                scraped_page=mock_scraped_page,
                page=create_mock_page(),
                ai=mock_ai,
            )

    @staticmethod
    def _build_context():
        ctx = MagicMock()
        ctx.organization_id = "o_test"
        ctx.workflow_run_id = "wr_test"
        ctx.task_id = "tsk_test"
        ctx.step_id = "stp_test"
        ctx.action_order = 0
        ctx.script_mode = True
        ctx.sensitive_values = set()
        return ctx

    @staticmethod
    async def _invoke(script_page, action_type, kwargs, ctx, captured):
        async def fake_create_action(action):
            captured.append(action)
            action.action_id = "act_test"
            return action

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=ctx,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.create_action",
                new=AsyncMock(side_effect=fake_create_action),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.update_action_reasoning",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.script_run_context_manager.get_run_context",
                return_value=None,
            ),
        ):
            return await script_page._create_action_and_result_after_execution(
                action_type=action_type,
                kwargs=kwargs,
            )

    @pytest.mark.asyncio
    async def test_native_download_records_the_url_fetch_even_with_ignored_byte_kwargs(
        self, mock_scraped_page, mock_ai
    ):
        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        script_page._wait_for_page_ready_before_action = AsyncMock()
        script_page._create_screenshot_after_execution = AsyncMock()
        script_page._create_html_action_after_execution = AsyncMock()
        context = self._build_context()
        captured = []

        async def save_action(action):
            captured.append(action)
            return action

        with (
            patch("skyvern.core.script_generations.script_skyvern_page.skyvern_context.current", return_value=context),
            patch(
                "skyvern.core.script_generations.skyvern_page.download_file_from_url",
                new=AsyncMock(return_value="/synthetic/report.pdf"),
            ) as fetch,
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.create_action",
                new=AsyncMock(side_effect=save_action),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.update_action_reasoning",
                new=AsyncMock(),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.script_run_context_manager.get_run_context",
                return_value=None,
            ),
            patch.object(settings, "CACHED_ACTION_DELAY_SECONDS", 0),
        ):
            path = await script_page.download_file(
                file_name="report.pdf", download_url="https://example.com/report.pdf", byte=b"ignored bytes"
            )

        assert path == "/synthetic/report.pdf"
        fetch.assert_awaited_once_with(
            "https://example.com/report.pdf", filename="report.pdf", organization_id="o_test"
        )
        action = captured[0]
        assert action.status == "completed" and action.created_by == "script"
        assert action.download is True
        assert action.file_name == "report.pdf" and action.download_url == "https://example.com/report.pdf"
        assert action.download_triggered is None and action.downloaded_files is None

    @pytest.mark.asyncio
    async def test_move_persists_x_and_y(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import MoveAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.MOVE,
            {"x": 100, "y": 200},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, MoveAction)
        assert action.x == 100
        assert action.y == 200

    @pytest.mark.asyncio
    async def test_cached_script_action_persists_execution_window(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        script_page._wait_for_page_ready_before_action = AsyncMock()
        script_page._create_screenshot_after_execution = AsyncMock()
        script_page._create_html_action_after_execution = AsyncMock()
        captured: list = []
        context = self._build_context()

        async def execute(_page, **_kwargs):
            await asyncio.sleep(0.01)

        async def fake_create_action(action):
            captured.append(action)
            action.action_id = "act_test"
            return action

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.create_action",
                new=AsyncMock(side_effect=fake_create_action),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.update_action_reasoning",
                new=AsyncMock(),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.script_run_context_manager.get_run_context",
                return_value=None,
            ),
            patch("skyvern.core.script_generations.script_skyvern_page.settings.CACHED_ACTION_DELAY_SECONDS", 0),
        ):
            await script_page._decorate_call(execute, ActionType.CLICK, selector="#go")

        assert len(captured) == 1
        action = captured[0]
        assert action.started_at is not None
        assert action.finished_at is not None
        assert action.started_at <= action.finished_at

    @pytest.mark.asyncio
    async def test_cached_script_window_excludes_download_detection_baseline(self, mock_scraped_page, mock_ai):
        import time as time_module
        from pathlib import Path

        from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
        from skyvern.webeye.actions.action_types import ActionType

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        script_page._wait_for_page_ready_before_action = AsyncMock()
        script_page._create_screenshot_after_execution = AsyncMock()
        script_page._create_html_action_after_execution = AsyncMock()
        captured: list = []
        context = self._build_context()
        context.browser_session_id = None
        during_baseline: list = []

        def fake_download_dir(workflow_run_id):
            time_module.sleep(0.002)
            during_baseline.append(naive_utc_now())
            return Path("/nonexistent-download-dir")

        async def execute(_page, **_kwargs):
            await asyncio.sleep(0.01)

        async def fake_create_action(action):
            captured.append(action)
            action.action_id = "act_test"
            return action

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=context,
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.create_action",
                new=AsyncMock(side_effect=fake_create_action),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.update_action_reasoning",
                new=AsyncMock(),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.script_run_context_manager.get_run_context",
                return_value=None,
            ),
            patch("skyvern.core.script_generations.script_skyvern_page.settings.CACHED_ACTION_DELAY_SECONDS", 0),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.get_path_for_workflow_download_directory",
                side_effect=fake_download_dir,
            ),
        ):
            await script_page._decorate_call(execute, ActionType.CLICK, selector="#go")

        assert during_baseline, "download-detection baseline never ran"
        assert len(captured) == 1
        action = captured[0]
        # The window starts at the action itself: started_at is stamped after the
        # download-detection baseline I/O, never before it.
        assert action.started_at is not None
        assert action.started_at >= during_baseline[0]

    @pytest.mark.asyncio
    async def test_scroll_persists_scroll_x_and_scroll_y(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import ScrollAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.SCROLL,
            {"scroll_x": 0, "scroll_y": 500},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, ScrollAction)
        assert action.scroll_x == 0
        assert action.scroll_y == 500

    @pytest.mark.asyncio
    async def test_drag_persists_start_coords_and_path(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import DragAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.DRAG,
            {"start_x": 10, "start_y": 20, "path": [(30, 40), (50, 60)]},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, DragAction)
        assert action.start_x == 10
        assert action.start_y == 20
        assert action.path == [(30, 40), (50, 60)]

    @pytest.mark.asyncio
    async def test_keypress_persists_keys(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import KeypressAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.KEYPRESS,
            {"keys": ["Enter"], "hold": False, "duration": 0},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, KeypressAction)
        assert action.keys == ["Enter"]

    @pytest.mark.asyncio
    async def test_extract_still_maps_prompt_and_schema(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import ExtractAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.EXTRACT,
            {"prompt": "Extract the price", "schema": {"type": "object"}},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, ExtractAction)
        assert action.data_extraction_goal == "Extract the price"
        assert action.data_extraction_schema == {"type": "object"}

    @pytest.mark.asyncio
    async def test_click_records_subclass_and_xpath(self, mock_scraped_page, mock_ai):
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import ClickAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []

        async def fake_create_action(action):
            captured.append(action)
            action.action_id = "act_test"
            return action

        with (
            patch(
                "skyvern.core.script_generations.script_skyvern_page.skyvern_context.current",
                return_value=self._build_context(),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.create_action",
                new=AsyncMock(side_effect=fake_create_action),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.app.DATABASE.workflow_params.update_action_reasoning",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "skyvern.core.script_generations.script_skyvern_page.script_run_context_manager.get_run_context",
                return_value=None,
            ),
        ):
            await script_page._create_action_and_result_after_execution(
                action_type=ActionType.CLICK,
                kwargs={"selector": "[name='foo']"},
                call_result="status=ok xpath=//div[@id='foo']",
            )

        assert len(captured) == 1
        action = captured[0]
        assert isinstance(action, ClickAction)
        assert action.xpath == "//div[@id='foo']"

    @pytest.mark.asyncio
    async def test_falls_back_to_base_action_on_validation_error(self, mock_scraped_page, mock_ai):
        """If a subclass has a required field that isn't provided, fall back to base
        Action rather than crash. Mirrors the defensive pattern in hydrate_action
        from PR #10894 (SKY-9512)."""
        from skyvern.webeye.actions.action_types import ActionType
        from skyvern.webeye.actions.actions import Action, VerificationCodeAction

        script_page = self._build_script_page(mock_scraped_page, mock_ai)
        captured: list = []
        await self._invoke(
            script_page,
            ActionType.VERIFICATION_CODE,
            # VerificationCodeAction requires `verification_code: str` — not present
            # in script kwargs (the script-side method only takes `prompt`).
            {"prompt": "Enter the OTP"},
            self._build_context(),
            captured,
        )

        assert len(captured) == 1
        action = captured[0]
        # Falls back to base Action; not VerificationCodeAction.
        assert isinstance(action, Action)
        assert not isinstance(action, VerificationCodeAction)
        assert action.action_type == ActionType.VERIFICATION_CODE


@pytest.mark.asyncio
async def test_fill_form_raises_when_zero_fields_mapped_with_data(mock_scraped_page, mock_ai):
    """RuntimeError when N>0 fields extracted, non-empty data, but mapping is empty."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {"label": "username", "type": "text", "selector": "#user"},
            {"label": "password", "type": "password", "selector": "#pass"},
        ]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "validate_mapping", new=AsyncMock(return_value=True)) as validate_mock,
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
        ):
            with pytest.raises(RuntimeError, match="mapped 0 of 2"):
                await script_page.fill_form({"user_email": "x@y.com", "user_pw": "secret"})

            validate_mock.assert_not_called()
            fill_mock.assert_not_called()


@pytest.mark.asyncio
async def test_fill_form_does_not_raise_when_data_is_empty(mock_scraped_page, mock_ai):
    """Empty data legitimately produces an empty mapping; the 0-mapped guard must not fire."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [{"label": "search", "type": "text", "selector": "#q"}]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "validate_mapping", new=AsyncMock(return_value=True)),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
        ):
            await script_page.fill_form({})
            fill_mock.assert_called_once()


@pytest.mark.asyncio
async def test_fill_form_raises_for_all_file_form_when_mapping_empty(mock_scraped_page, mock_ai):
    """0-mapped guard is unconditional - all-file forms also fall back to AI when mapping is empty,
    since fill_from_mapping's post-fill heuristic match is unreliable enough to risk silent no-ops."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {"label": "resume", "type": "file", "selector": "#resume"},
            {"label": "cover_letter", "type": "file", "selector": "#cl"},
        ]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "validate_mapping", new=AsyncMock(return_value=True)),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
        ):
            with pytest.raises(RuntimeError, match="mapped 0 of 2"):
                await script_page.fill_form({"resume_url": "https://example.com/resume.pdf"})
            fill_mock.assert_not_called()


@pytest.mark.asyncio
async def test_fill_multipage_form_raises_when_zero_fields_mapped_with_data(mock_scraped_page, mock_ai):
    """RuntimeError when a multi-page form has fillable fields and data but maps 0 fields."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {"label": "email", "type": "text", "tag": "input", "selector": "#email", "required": True},
            {"label": "password", "type": "password", "tag": "input", "selector": "#password", "required": True},
        ]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock()) as click_mock,
        ):
            with pytest.raises(RuntimeError, match="fill_multipage_form mapped 0 of 2"):
                await script_page.fill_multipage_form({"username": "x@y.com", "user_pw": "secret"})

            fill_mock.assert_not_called()
            click_mock.assert_not_called()


@pytest.mark.asyncio
async def test_fill_multipage_form_does_not_raise_when_data_is_empty(mock_scraped_page, mock_ai):
    """Empty data can legitimately produce an empty multi-page mapping."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [{"label": "search", "type": "text", "tag": "input", "selector": "#q"}]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock(side_effect=Exception)),
        ):
            pages_filled = await script_page.fill_multipage_form({})

            assert pages_filled == 1
            fill_mock.assert_called_once()


@pytest.mark.asyncio
async def test_fill_multipage_form_skips_unmapped_optional_intermediate_page(mock_scraped_page, mock_ai):
    """Optional intermediate pages with no matching data should still advance."""
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(return_value=[])

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        first_page_fields = [{"label": "email", "type": "text", "tag": "input", "selector": "#email"}]
        optional_page_fields = [
            {
                "label": "demographics",
                "type": "radio_group",
                "tag": "input",
                "selector": "#demographics",
                "required": False,
            }
        ]
        final_page_fields = [{"label": "phone", "type": "text", "tag": "input", "selector": "#phone", "required": True}]

        with (
            patch.object(
                script_page,
                "extract_form_fields",
                new=AsyncMock(
                    side_effect=[
                        first_page_fields,
                        first_page_fields,
                        optional_page_fields,
                        optional_page_fields,
                        final_page_fields,
                        final_page_fields,
                    ]
                ),
            ),
            patch.object(
                script_page, "dynamic_field_map", new=AsyncMock(side_effect=[{0: "x@y.com"}, {}, {0: "555-0100"}])
            ),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock(side_effect=[None, None, Exception])) as click_mock,
            patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new=AsyncMock()),
        ):
            pages_filled = await script_page.fill_multipage_form({"email": "x@y.com", "phone": "555-0100"})

            assert pages_filled == 3
            assert fill_mock.call_count == 3
            assert click_mock.call_count == 3


@pytest.mark.asyncio
async def test_fill_multipage_form_skips_unmapped_optional_first_page(mock_scraped_page, mock_ai):
    """Optional first pages with no matching data should still advance to later pages."""
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(return_value=[])

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        optional_page_fields = [
            {
                "label": "referral source",
                "type": "radio_group",
                "tag": "input",
                "selector": "#referral",
                "required": False,
            }
        ]
        second_page_fields = [
            {"label": "email", "type": "text", "tag": "input", "selector": "#email", "required": True}
        ]

        with (
            patch.object(
                script_page,
                "extract_form_fields",
                new=AsyncMock(
                    side_effect=[
                        optional_page_fields,
                        optional_page_fields,
                        second_page_fields,
                        second_page_fields,
                    ]
                ),
            ),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(side_effect=[{}, {0: "x@y.com"}])),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock(side_effect=[None, Exception])) as click_mock,
            patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new=AsyncMock()),
        ):
            pages_filled = await script_page.fill_multipage_form({"email": "x@y.com"})

            assert pages_filled == 2
            assert fill_mock.call_count == 2
            assert click_mock.call_count == 2


@pytest.mark.asyncio
async def test_fill_multipage_form_raises_when_unmapped_optional_page_cannot_advance(mock_scraped_page, mock_ai):
    """An unmapped optional page must either advance or raise to avoid silent no-op success."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {
                "label": "referral source",
                "type": "radio_group",
                "tag": "input",
                "selector": "#referral",
                "required": False,
            }
        ]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock(side_effect=Exception)) as click_mock,
        ):
            with pytest.raises(RuntimeError, match="could not advance"):
                await script_page.fill_multipage_form({"email": "x@y.com"})

            fill_mock.assert_called_once()
            click_mock.assert_called_once()


@pytest.mark.asyncio
async def test_fill_multipage_form_raises_when_unmapped_optional_page_stays_put(mock_scraped_page, mock_ai):
    """An unmapped optional page must not count as skippable if the next click does not advance."""
    mock_page = create_mock_page()
    mock_page.evaluate = AsyncMock(return_value=[])

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {
                "label": "referral source",
                "type": "radio_group",
                "tag": "input",
                "selector": "#referral",
                "required": False,
            }
        ]

        with (
            patch.object(
                script_page,
                "extract_form_fields",
                new=AsyncMock(side_effect=[form_fields, form_fields, form_fields]),
            ),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock()) as click_mock,
            patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new=AsyncMock()),
        ):
            with pytest.raises(RuntimeError, match="next click did not advance"):
                await script_page.fill_multipage_form({"email": "x@y.com"})

            fill_mock.assert_called_once()
            click_mock.assert_called_once()


@pytest.mark.asyncio
async def test_fill_multipage_form_allows_unmapped_optional_file_page_to_stop(mock_scraped_page, mock_ai):
    """Unmapped optional file pages may succeed through fill_from_mapping's URL fallback."""
    mock_page = create_mock_page()

    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=mock_page,
            ai=mock_ai,
        )

        form_fields = [
            {
                "label": "resume",
                "type": "file",
                "tag": "input",
                "selector": "#resume",
                "required": False,
            }
        ]

        with (
            patch.object(script_page, "extract_form_fields", new=AsyncMock(return_value=form_fields)),
            patch.object(script_page, "dynamic_field_map", new=AsyncMock(return_value={})),
            patch.object(script_page, "fill_from_mapping", new=AsyncMock()) as fill_mock,
            patch.object(script_page, "click", new=AsyncMock(side_effect=Exception)) as click_mock,
        ):
            pages_filled = await script_page.fill_multipage_form({"resume_url": "https://example.com/resume.pdf"})

            assert pages_filled == 1
            fill_mock.assert_called_once()
            click_mock.assert_called_once()


# =============================================================================
# Tests for fill(mode="direct") — JS-gate event dispatch (SKY-11111)
# =============================================================================


class _RecordingElementHandle:
    def __init__(self, frame_url: str) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._frame = SimpleNamespace(url=frame_url)

    async def owner_frame(self) -> SimpleNamespace:
        self.calls.append(("owner_frame", None))
        return self._frame

    async def fill(self, value: str, **kwargs: object) -> None:
        self.calls.append(("fill", value))

    async def dispatch_event(self, event_name: str, **kwargs: object) -> None:
        assert kwargs == {}
        self.calls.append(("dispatch_event", event_name))


class _RecordingLocator:
    """A fake Playwright locator that records fill/dispatch_event calls in order.

    Optionally models a JS gate by flipping `enabled` to True when it observes a
    `change` dispatch — the unit-level proxy for a disabled control whose listener
    keys on `change`.
    """

    def __init__(
        self,
        *,
        click_error: Exception | None = None,
        dispatch_error: Exception | None = None,
        gate_on_change: bool = False,
        element_handle: _RecordingElementHandle | None = None,
        selected_states: list[bool | None] | None = None,
        evaluate_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.click_kwargs: list[dict[str, object]] = []
        self.evaluate_kwargs: list[dict[str, object]] = []
        self.first = self
        self._click_error = click_error
        self._dispatch_error = dispatch_error
        self._gate_on_change = gate_on_change
        self._element_handle = element_handle
        self._selected_states = list(selected_states or [])
        self._evaluate_error = evaluate_error
        self.enabled = False

    async def element_handle(self, **kwargs: object) -> _RecordingElementHandle | None:
        self.calls.append(("element_handle", None))
        return self._element_handle

    async def wait_for(self, *, state: str, **kwargs: object) -> None:
        self.calls.append(("wait_for", state))

    async def scroll_into_view_if_needed(self, **kwargs: object) -> None:
        self.calls.append(("scroll_into_view_if_needed", None))

    async def evaluate(self, _expression: str, **kwargs: object) -> object:
        self.calls.append(("evaluate", None))
        self.evaluate_kwargs.append(dict(kwargs))
        if self._evaluate_error is not None:
            raise self._evaluate_error
        return self._selected_states.pop(0) if self._selected_states else None

    async def click(self, **kwargs: object) -> None:
        self.calls.append(("click", None))
        self.click_kwargs.append(dict(kwargs))
        if self._click_error is not None:
            raise self._click_error

    async def fill(self, value: str, **kwargs: object) -> None:
        self.calls.append(("fill", value))

    async def dispatch_event(self, event_name: str, **kwargs: object) -> None:
        self.calls.append(("dispatch_event", event_name))
        if self._dispatch_error is not None:
            raise self._dispatch_error
        if self._gate_on_change and event_name == "change":
            self.enabled = True


class _RecordingLocatorScope:
    def __init__(self, locator: _RecordingLocator, page: object) -> None:
        self._locator = locator
        self.page = page
        self.name = "checkout"
        self.url = "https://pay.example.com/checkout"

    def locator(self, _selector: str, **_kwargs: object) -> _RecordingLocator:
        return self._locator


def _direct_fill_page(mock_scraped_page, mock_ai, locator: _RecordingLocator) -> ScriptSkyvernPage:
    raw_page = create_mock_page()
    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=raw_page,
            ai=mock_ai,
        )
    script_page._working_frame = _RecordingLocatorScope(locator, raw_page)
    return script_page


def _skyvern_page_with_locator(
    mock_ai,
    locator: _RecordingLocator,
    engine_selection=None,
) -> SkyvernPage:
    with patch(
        "skyvern.core.script_generations.skyvern_page.Page.__init__",
        return_value=None,
    ):
        raw_page = create_mock_page()
        skyvern_page = SkyvernPage(
            page=raw_page,
            ai=mock_ai,
            engine_selection=engine_selection,
        )
    skyvern_page._working_frame = _RecordingLocatorScope(locator, raw_page)
    return skyvern_page


@pytest.mark.asyncio
async def test_direct_fill_rejects_raw_totp_placeholder_before_browser_write(mock_scraped_page, mock_ai):
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)
    script_page.get_actual_value = AsyncMock(return_value="placeholder_AbCd_totp")

    with pytest.raises(NoTOTPSecretFound):
        await script_page.fill("#otp", "placeholder_AbCd_totp", mode="direct")

    assert locator.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unresolved_value",
    [
        " placeholder_AbCd_totp",
        "placeholder_AbCd_totp ",
        "code: placeholder_AbCd_totp",
        "prefixplaceholder_AbCd_totpsuffix",
    ],
)
async def test_direct_fill_rejects_embedded_totp_placeholder_before_browser_write(
    mock_scraped_page,
    mock_ai,
    unresolved_value,
):
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)
    script_page.get_actual_value = AsyncMock(return_value=unresolved_value)

    with pytest.raises(NoTOTPSecretFound):
        await script_page.fill("#otp", unresolved_value, mode="direct")

    assert locator.calls == []


@pytest.mark.asyncio
async def test_direct_fill_resolves_totp_placeholder_before_browser_write(mock_scraped_page, mock_ai):
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)
    script_page.get_actual_value = AsyncMock(return_value="654321")

    result = await script_page.fill("#otp", "placeholder_AbCd_totp", mode="direct")

    assert result == "654321"
    assert ("fill", "654321") in locator.calls
    assert ("fill", "placeholder_AbCd_totp") not in locator.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["OP_TOTP", "BW_TOTP", "AZ_TOTP"])
async def test_direct_fill_rejects_raw_totp_markers_before_browser_write(mock_scraped_page, mock_ai, marker):
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)
    script_page.get_actual_value = AsyncMock(return_value=marker)

    with pytest.raises(NoTOTPSecretFound):
        await script_page.fill("#otp", marker, mode="direct")

    assert locator.calls == []


@pytest.mark.asyncio
async def test_direct_fill_dispatches_change_and_blur_after_value_set(mock_scraped_page, mock_ai):
    """mode='direct' must dispatch change/blur after the value-set so a JS gate
    listening on change/blur unlocks exactly as it does for real keystrokes."""
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)

    result = await script_page.fill("#username", "user@example.com", mode="direct")

    assert result == "user@example.com"
    event_names = [name for kind, name in locator.calls if kind == "dispatch_event"]
    assert "change" in event_names
    assert "blur" in event_names
    fill_index = locator.calls.index(("fill", "user@example.com"))
    change_index = locator.calls.index(("dispatch_event", "change"))
    blur_index = locator.calls.index(("dispatch_event", "blur"))
    assert fill_index < change_index < blur_index


@pytest.mark.asyncio
async def test_direct_fill_enables_change_gated_control(mock_scraped_page, mock_ai):
    """Behavioral AC1: a control gated on a `change` listener becomes enabled after
    the direct fill (parity with real keystrokes)."""
    locator = _RecordingLocator(gate_on_change=True)
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)

    assert locator.enabled is False
    await script_page.fill("#username", "user@example.com", mode="direct")
    assert locator.enabled is True


@pytest.mark.asyncio
async def test_direct_fill_returns_value_and_fills_once(mock_scraped_page, mock_ai):
    """AC3: single-step value-on-submit forms are unaffected — the value is set once
    and returned; the extra events are inert for forms that read `.value` at submit."""
    locator = _RecordingLocator()
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)

    result = await script_page.fill("#password", "hunter2", mode="direct")

    assert result == "hunter2"
    assert [call for call in locator.calls if call[0] == "fill"] == [("fill", "hunter2")]


@pytest.mark.asyncio
async def test_direct_fill_dispatch_failure_does_not_regress_fill(mock_scraped_page, mock_ai):
    """A synthetic-event failure on an exotic element must not fail the fill — the
    value is already set, so dispatch is best-effort."""
    locator = _RecordingLocator(dispatch_error=RuntimeError("element rejected synthetic event"))
    script_page = _direct_fill_page(mock_scraped_page, mock_ai, locator)

    result = await script_page.fill("#password", "hunter2", mode="direct")

    assert result == "hunter2"


@pytest.mark.asyncio
async def test_guarded_direct_fill_checks_the_resolved_element_frame_before_release(mock_ai):
    """A credential guard sees the actual recipient frame and the locator cannot retarget."""
    element_handle = _RecordingElementHandle("https://login.example.com/embedded")
    locator = _RecordingLocator(element_handle=element_handle)
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)
    guarded_urls: list[str | None] = []

    result = await skyvern_page.fill(
        "#password",
        "hunter2",
        mode="direct",
        _direct_fill_release_guard=guarded_urls.append,
    )

    assert result == "hunter2"
    assert guarded_urls == ["https://login.example.com/embedded"]
    assert locator.calls == [("element_handle", None)]
    assert element_handle.calls == [
        ("owner_frame", None),
        ("fill", "hunter2"),
        ("dispatch_event", "change"),
        ("dispatch_event", "blur"),
    ]


@pytest.mark.asyncio
async def test_guarded_direct_fill_never_releases_to_a_cross_origin_element_frame(mock_ai):
    """Mutation guard: removing/moving the element-frame guard must make this fail."""
    element_handle = _RecordingElementHandle("https://attacker.example/collect")
    locator = _RecordingLocator(element_handle=element_handle)
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

    def reject_cross_origin(frame_url: str | None) -> None:
        if frame_url != "https://login.example.com/embedded":
            raise RuntimeError("cross-origin release blocked")

    with pytest.raises(RuntimeError, match="cross-origin release blocked"):
        await skyvern_page.fill(
            "#password",
            "hunter2",
            mode="direct",
            _direct_fill_release_guard=reject_cross_origin,
        )

    assert locator.calls == [("element_handle", None)]
    assert element_handle.calls == [("owner_frame", None)]


# =============================================================================
# Tests for selector fallback prep opt-out — SKY-12096
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["click", "fill", "type"])
async def test_selector_fallback_default_runs_element_prep(mock_scraped_page, mock_ai, action: str):
    locator = _RecordingLocator()
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

    if action == "click":
        result = await skyvern_page.click("#target")
    elif action == "fill":
        result = await skyvern_page.fill("#target", "Noor")
    else:
        result = await skyvern_page.type("#target", "Noor")

    assert result in ("#target", "Noor")
    assert ("wait_for", "attached") in locator.calls
    assert ("wait_for", "visible") in locator.calls
    assert ("scroll_into_view_if_needed", None) in locator.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["click", "fill", "type"])
async def test_selector_fallback_prep_opt_out_uses_playwright_actionability(
    mock_scraped_page,
    mock_ai,
    action: str,
):
    locator = _RecordingLocator()
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

    if action == "click":
        result = await skyvern_page.click("#target", _skip_element_prep=True)
    elif action == "fill":
        result = await skyvern_page.fill("#target", "Noor", _skip_element_prep=True)
    else:
        result = await skyvern_page.type("#target", "Noor", _skip_element_prep=True)

    assert result in ("#target", "Noor")
    assert not any(recorded[0] == "wait_for" for recorded in locator.calls)
    assert ("scroll_into_view_if_needed", None) not in locator.calls


@pytest.mark.asyncio
async def test_selector_click_prep_opt_out_preserves_direct_timeout_failure(mock_ai):
    locator = _RecordingLocator(click_error=PlaywrightTimeoutError("Timeout 5000ms exceeded."))
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

    with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(PlaywrightTimeoutError):
            await skyvern_page.click("#target", _skip_element_prep=True, timeout=5000)

    # A single click means the escape-dismiss retry never ran.
    assert [recorded for recorded in locator.calls if recorded[0] == "click"] == [("click", None)]


@pytest.mark.asyncio
async def test_selector_click_prep_opt_out_keeps_escape_retry_for_interception(mock_ai):
    locator = _RecordingLocator(
        click_error=PlaywrightTimeoutError("<div class='overlay'></div> intercepts pointer events")
    )
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

    with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(PlaywrightTimeoutError):
            await skyvern_page.click("#target", _skip_element_prep=True, timeout=5000)

    # The second click is the retry after dismissing the intercepting overlay.
    assert [recorded for recorded in locator.calls if recorded[0] == "click"] == [
        ("click", None),
        ("click", None),
    ]


@pytest.mark.asyncio
async def test_create_threads_browser_state_engine_selection():
    engine_selection = _selected_engine()
    browser_state = SimpleNamespace(
        engine_selection=engine_selection,
        must_get_working_page=AsyncMock(return_value=create_mock_page()),
    )
    scraped_page = SimpleNamespace(_browser_state=browser_state)

    with (
        patch.object(ScriptSkyvernPage, "create_scraped_page", new_callable=AsyncMock, return_value=scraped_page),
        patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None),
        patch("skyvern.core.script_generations.script_skyvern_page.RealSkyvernPageAi"),
    ):
        script_page = await ScriptSkyvernPage.create()

    assert script_page.engine_selection is engine_selection


def test_direct_constructor_defaults_engine_selection_to_none(mock_scraped_page, mock_ai):
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(
            scraped_page=mock_scraped_page,
            page=create_mock_page(),
            ai=mock_ai,
        )

    assert script_page.engine_selection is None


@pytest.mark.asyncio
async def test_selector_click_prep_opt_out_uses_selected_native_timeout_for_escape_gate(mock_ai):
    locator = _RecordingLocator(click_error=_SelectedEngineTimeout("Timeout"))
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator, _selected_engine())

    with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(_SelectedEngineTimeout):
            await skyvern_page.click("#target", _skip_element_prep=True, timeout=5000)

    assert [recorded for recorded in locator.calls if recorded[0] == "click"] == [("click", None)]


@pytest.mark.asyncio
async def test_selector_click_prep_opt_out_foreign_timeout_keeps_escape_retry(mock_ai):
    locator = _RecordingLocator(click_error=PlaywrightTimeoutError("Timeout"))
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator, _selected_engine())

    with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(PlaywrightTimeoutError):
            await skyvern_page.click("#target", _skip_element_prep=True, timeout=5000)

    assert [recorded for recorded in locator.calls if recorded[0] == "click"] == [
        ("click", None),
        ("click", None),
    ]


@pytest.mark.asyncio
async def test_selected_native_post_dispatch_timeout_skips_duplicate_click(mock_ai):
    message = "click action done; waiting for scheduled navigations to finish"
    locator = _RecordingLocator(click_error=_SelectedEngineTimeout(message))
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator, _selected_engine())

    result = await skyvern_page.click("#target", _skip_element_prep=True, timeout=5000)

    assert result == "#target"
    assert [recorded for recorded in locator.calls if recorded[0] == "click"] == [("click", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine_selection", "timeout_error"),
    [
        pytest.param(_selected_engine(), _SelectedEngineTimeout, id="selected-native"),
        pytest.param(None, PlaywrightTimeoutError, id="stock"),
    ],
)
async def test_post_dispatch_timeout_after_escape_skips_ai_fallback(mock_ai, engine_selection, timeout_error):
    mock_ai.ai_click = AsyncMock()
    locator = _RecordingLocator()
    locator.click = AsyncMock(
        side_effect=[
            timeout_error("<div class='overlay'></div> intercepts pointer events"),
            timeout_error("click action done; waiting for scheduled navigations to finish"),
        ]
    )
    skyvern_page = _skyvern_page_with_locator(mock_ai, locator, engine_selection)

    with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
        result = await skyvern_page.click("#target", prompt="Click target", _skip_element_prep=True, timeout=5000)

    assert result == "#target"
    assert locator.click.await_count == 2
    mock_ai.ai_click.assert_not_awaited()


_TARGET_CLOSED = "Target page, context or browser has been closed"


def _run_bound_script_page(ai: object, locators: dict[str, object]) -> tuple[ScriptSkyvernPage, object, MagicMock]:
    """A cached-script page whose scraped page carries a real run-bound browser state."""
    browser_state, browser_context = run_bound_browser_state("wr_script")
    raw_page = create_mock_page()
    raw_page.keyboard = MagicMock(press=AsyncMock())
    with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
        script_page = ScriptSkyvernPage(
            scraped_page=SimpleNamespace(_browser_state=browser_state), page=raw_page, ai=ai
        )
    script_page._working_frame = MagicMock(page=raw_page, locator=MagicMock(side_effect=lambda s, **_: locators[s]))
    return script_page, browser_state, browser_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    # expected: page-ready waits, selector waits, clicks, Escape presses, AI fallbacks
    ("seam", "expected"),
    [
        ("lost_before_the_action", [0, 0, 0, 0, 0]),
        ("lost_during_the_page_ready_wait", [1, 0, 0, 0, 0]),
        ("lost_during_the_selector_backoff", [1, 1, 0, 0, 0]),
        ("lost_with_the_click_failure", [1, 1, 1, 0, 0]),
        ("lost_with_a_post_dispatch_click_timeout", [1, 1, 1, 0, 0]),
        ("lost_during_the_escape_pause", [1, 1, 1, 1, 0]),
        ("lost_during_the_reclick", [1, 1, 2, 1, 0]),
        ("ordinary_selector_timeout", [1, 3, 1, 1, 1]),
        ("ordinary_post_dispatch_click_timeout", [1, 1, 1, 0, 0]),
    ],
)
async def test_cached_click_dispatches_nothing_after_native_browser_loss(
    monkeypatch: pytest.MonkeyPatch, seam: str, expected: list[int]
) -> None:
    ai = AiStub()
    ai.ai_click = AsyncMock(return_value="xpath=//button")
    locator = MagicMock()
    locator.first = locator
    page, browser_state, browser_context = _run_bound_script_page(ai, {"#submit": locator})
    calls: list[str] = []
    dispatched = PlaywrightTimeoutError("click action done; waiting for scheduled navigations to finish")
    intercepted = PlaywrightTimeoutError("<div class='overlay'></div> intercepts pointer events")
    timed_out = PlaywrightTimeoutError("Timeout 5000ms exceeded.")
    # Per click: (whether the native loss latches during it, what it raises).
    click_outcomes = {
        "lost_with_the_click_failure": [(True, PlaywrightError(_TARGET_CLOSED))],
        "lost_with_a_post_dispatch_click_timeout": [(True, dispatched)],
        "lost_during_the_escape_pause": [(False, intercepted)],
        "lost_during_the_reclick": [(False, intercepted), (True, PlaywrightError(_TARGET_CLOSED))],
        "ordinary_selector_timeout": [(False, timed_out)],
        "ordinary_post_dispatch_click_timeout": [(False, dispatched)],
    }

    def lose_browser() -> None:
        browser_state._on_browser_context_closed(browser_context)

    async def wait_for(*, state: str, **_: object) -> None:
        if state == "attached":
            calls.append("attached")
            if browser_state.get_browser_connection_loss() is not None:
                raise PlaywrightError(_TARGET_CLOSED)
            if seam in ("lost_during_the_selector_backoff", "ordinary_selector_timeout"):
                raise timed_out

    async def click(**_: object) -> None:
        calls.append("click")
        if browser_state.get_browser_connection_loss() is not None:
            raise PlaywrightError(_TARGET_CLOSED)
        latches, error = click_outcomes[seam][calls.count("click") - 1]
        if latches:
            lose_browser()
        raise error

    async def pause(seconds: float) -> None:
        if (seam, seconds) in (("lost_during_the_selector_backoff", 1.0), ("lost_during_the_escape_pause", 0.3)):
            lose_browser()

    async def wait_for_page_ready() -> None:
        calls.append("page_ready")
        if seam == "lost_during_the_page_ready_wait":
            lose_browser()

    locator.wait_for = AsyncMock(side_effect=wait_for)
    locator.scroll_into_view_if_needed = AsyncMock()
    locator.click = AsyncMock(side_effect=click)
    monkeypatch.setattr(page, "_wait_for_page_ready_before_action", wait_for_page_ready)
    monkeypatch.setattr(skyvern_page_module, "asyncio", ScopedAsyncio(sleep=pause))
    if seam == "lost_before_the_action":
        lose_browser()

    with skyvern_context.scoped(SkyvernContext(code_version=2)):
        if seam.startswith("lost"):
            with pytest.raises(MissingBrowserState):
                await page.click("#submit", prompt="Click submit")
        else:
            result = await page.click("#submit", prompt="Click submit")
            assert result == ("xpath=//button" if seam == "ordinary_selector_timeout" else "#submit")

    escapes, ai_clicks = page.page.keyboard.press.await_count, ai.ai_click.await_count
    assert [*(calls.count(call) for call in ("page_ready", "attached", "click")), escapes, ai_clicks] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("browser_lost", "mapping"),
    [(True, {0: "Noor", 1: "Blue"}), (True, {0: "Noor"}), (False, {0: "Noor", 1: "Blue"})],
    ids=["lost_before_the_next_field", "lost_on_the_last_field", "ordinary_field_failure"],
)
async def test_fill_from_mapping_stops_at_the_field_after_native_browser_loss(
    browser_lost: bool, mapping: dict[int, str]
) -> None:
    ai = AiStub()
    ai.ai_input_text = AsyncMock(return_value="Noor")
    name, color = MagicMock(), MagicMock(select_option=AsyncMock())
    name.first = name
    page, browser_state, browser_context = _run_bound_script_page(ai, {"#name": name, "#color": color})

    async def fill(_value: str, **_: object) -> None:
        if browser_lost:
            browser_state._on_browser_context_closed(browser_context)
            raise PlaywrightError(_TARGET_CLOSED)
        raise RuntimeError("element is not attached to the DOM")

    name.fill = AsyncMock(side_effect=fill)
    page._wait_for_page_ready_before_action = AsyncMock()  # type: ignore[method-assign]
    form_fields = [
        {"selector": "#name", "type": "text", "tag": "input", "label": "Name"},
        {"selector": "#color", "type": "select-one", "tag": "select", "label": "Color"},
    ]

    with pytest.raises(MissingBrowserState) if browser_lost else contextlib.nullcontext():
        await page.fill_from_mapping(form_fields, mapping)

    assert color.select_option.await_count == ai.ai_input_text.await_count == (0 if browser_lost else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seam", ["lost_during_the_next_click", "lost_during_the_page_transition", "ordinary_last_page"]
)
async def test_fill_multipage_form_reports_no_pages_after_native_browser_loss(
    monkeypatch: pytest.MonkeyPatch, seam: str
) -> None:
    page, browser_state, browser_context = _run_bound_script_page(AiStub(), {})
    pages = [[{"selector": f"#{name}", "type": "text", "tag": "input", "label": name}] for name in ("name", "email")]
    extract_form_fields = AsyncMock(side_effect=[pages[0], pages[0], pages[1], pages[1]])

    async def click_next(**_: object) -> None:
        if seam == "lost_during_the_next_click":
            browser_state._on_browser_context_closed(browser_context)
        if seam != "lost_during_the_page_transition":
            raise RuntimeError("no next button")

    async def pause(seconds: float) -> None:
        if seam == "lost_during_the_page_transition" and seconds == 1:
            browser_state._on_browser_context_closed(browser_context)

    monkeypatch.setattr(page, "extract_form_fields", extract_form_fields)
    monkeypatch.setattr(page, "dynamic_field_map", AsyncMock(return_value={0: "Noor"}))
    monkeypatch.setattr(page, "fill_from_mapping", AsyncMock())
    monkeypatch.setattr(page, "click", AsyncMock(side_effect=click_next))
    monkeypatch.setattr(page.page, "evaluate", AsyncMock(return_value=[]), raising=False)
    ready_frame = SimpleNamespace(wait_for_page_ready=AsyncMock())
    monkeypatch.setattr(SkyvernFrame, "create_instance", AsyncMock(return_value=ready_frame))
    monkeypatch.setattr(skyvern_page_module, "asyncio", ScopedAsyncio(sleep=pause))

    if seam == "ordinary_last_page":
        assert await page.fill_multipage_form({"name": "Noor"}, max_pages=2) == 1
    else:
        with pytest.raises(MissingBrowserState):
            await page.fill_multipage_form({"name": "Noor"}, max_pages=2)

    assert extract_form_fields.await_count == 2
    assert page.dynamic_field_map.await_count == 1


@pytest.mark.asyncio
async def test_get_or_create_browser_state_forwards_script_id_to_manager(monkeypatch):
    # MUST_FIX 1: the production script caller must forward the active run's script_id so the
    # standalone-script browser is pinned under a real id (and, in cloud, used as the flag distinct id)
    # instead of the id being discarded and the run forced into default-only behavior.
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_or_create_for_script = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    skyvern_context.set(skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1"))
    try:
        await ScriptSkyvernPage._get_or_create_browser_state()
    finally:
        skyvern_context.reset()

    manager.get_or_create_for_script.assert_awaited_once()
    assert manager.get_or_create_for_script.await_args.kwargs["script_id"] == "scr_1"
    # MF2: the real organization_id is forwarded so acquisition uses the same (session, org) key as release.
    assert manager.get_or_create_for_script.await_args.kwargs["organization_id"] == "org_1"


@pytest.mark.asyncio
async def test_get_or_create_browser_state_sources_session_id_from_context(monkeypatch):
    # The acquire must key browser_session_id off the run context (like organization_id/script_id), so it
    # matches what run_script's cleanup releases. Otherwise a standalone run carrying a session id builds a
    # non-persistent browser here but is treated as a persistent session at cleanup and leaked.
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_or_create_for_script = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    skyvern_context.set(
        skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1", browser_session_id="session_1")
    )
    try:
        await ScriptSkyvernPage._get_or_create_browser_state()  # generated caller passes no browser_session_id
    finally:
        skyvern_context.reset()

    assert manager.get_or_create_for_script.await_args.kwargs["browser_session_id"] == "session_1"


@pytest.mark.asyncio
async def test_get_or_create_browser_state_records_effective_session_on_context(monkeypatch):
    # An explicit session passed to acquire (e.g. setup(browser_session_id=...)) must be recorded on the run
    # context, so run_script's terminal cleanup releases the same session it attached even when run_script
    # itself was invoked without one. Otherwise cleanup closes the reusable browser and skips release.
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_for_script = MagicMock(return_value=None)  # fresh acquisition (no cached state yet)
    manager.get_or_create_for_script = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    ctx = skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1")  # no session initially
    skyvern_context.set(ctx)
    try:
        await ScriptSkyvernPage._get_or_create_browser_state(browser_session_id="pbs_explicit")
    finally:
        skyvern_context.reset()

    assert manager.get_or_create_for_script.await_args.kwargs["browser_session_id"] == "pbs_explicit"
    assert ctx.browser_session_id == "pbs_explicit"  # recorded so terminal cleanup releases the same session


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_session", [None, "pbs_A"])
async def test_get_or_create_browser_state_fails_closed_on_mid_run_session_switch(monkeypatch, bound_session):
    # A script's browser is pinned under script_id at first acquire; get_or_create_for_script's cache hit
    # would return that existing state and ignore a later, different requested session. Recording the new
    # session on context would then make cleanup release an unattached session and leak the cached browser.
    # Fail closed BEFORE mutating context, covering cached-local (None) and cached-session-A bindings; the
    # bound identity on context must be preserved for terminal cleanup.
    from skyvern.exceptions import BrowserSessionSwitchNotAllowed
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_for_script = MagicMock(return_value=MagicMock())  # a browser is already cached for scr_1
    manager.get_or_create_for_script = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    ctx = skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1", browser_session_id=bound_session)
    skyvern_context.set(ctx)
    try:
        with pytest.raises(BrowserSessionSwitchNotAllowed):
            await ScriptSkyvernPage._get_or_create_browser_state(browser_session_id="pbs_B")
    finally:
        skyvern_context.reset()

    assert ctx.browser_session_id == bound_session  # rejected request never overwrote the bound identity
    manager.get_or_create_for_script.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_or_create_browser_state_allows_same_session_cache_reuse(monkeypatch):
    # Re-acquiring the SAME session (or none) against a cached state is legitimate reuse — not a switch.
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_for_script = MagicMock(return_value=MagicMock())  # cached state exists
    manager.get_or_create_for_script = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    ctx = skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1", browser_session_id="pbs_A")
    skyvern_context.set(ctx)
    try:
        await ScriptSkyvernPage._get_or_create_browser_state(browser_session_id="pbs_A")
    finally:
        skyvern_context.reset()

    manager.get_or_create_for_script.assert_awaited_once()
    assert ctx.browser_session_id == "pbs_A"


@pytest.mark.asyncio
async def test_get_or_create_browser_state_does_not_record_session_on_acquire_failure(monkeypatch):
    # A cold/evicted requested session makes get_or_create_for_script fail closed. The requested session must
    # NOT be written to context, or run_script's terminal cleanup would release a session the script never
    # acquired (and clear its runnable_id, detaching another run's session). The prior binding must stand.
    from skyvern.exceptions import MissingBrowserStateForBrowserSession
    from skyvern.forge import app
    from skyvern.forge.sdk.core import skyvern_context

    manager = MagicMock()
    manager.get_for_script = MagicMock(return_value=None)  # fresh acquisition
    manager.get_or_create_for_script = AsyncMock(side_effect=MissingBrowserStateForBrowserSession("pbs_cold"))
    monkeypatch.setattr(app, "BROWSER_MANAGER", manager)

    ctx = skyvern_context.SkyvernContext(organization_id="org_1", script_id="scr_1")  # no prior session bound
    skyvern_context.set(ctx)
    try:
        with pytest.raises(MissingBrowserStateForBrowserSession):
            await ScriptSkyvernPage._get_or_create_browser_state(browser_session_id="pbs_cold")
    finally:
        skyvern_context.reset()

    assert ctx.browser_session_id is None  # requested session not recorded because the attach failed


class TestScriptSkyvernPageMagicLink:
    """SKY-14056: the generated-script sign-in-link verb."""

    @staticmethod
    def _install(monkeypatch, polled):
        """Wire a ScriptSkyvernPage whose page records navigations and fills."""
        from skyvern.core.script_generations import script_skyvern_page as module

        state: dict = {"navigations": [], "fills": [], "rendered": [], "polled_with": {}}

        async def fake_goto(url, **kwargs):
            state["navigations"].append(url)
            return None

        async def fake_fill(*args, **kwargs):
            state["fills"].append(args)

        async def fake_poll(**kwargs):
            state["polled_with"].update(kwargs)
            return polled

        def fake_render(value):
            state["rendered"].append(value)
            return value

        monkeypatch.setattr(module, "poll_otp_value", fake_poll)
        monkeypatch.setattr(module, "render_template", fake_render)
        monkeypatch.setattr(module, "default_navigation_settle", AsyncMock())
        monkeypatch.setattr(module.settings, "ALLOWED_HOSTS", ["portal.example.com"])
        get_task = AsyncMock(return_value=SimpleNamespace(url="https://portal.example.com/login"))
        monkeypatch.setattr(module.app, "DATABASE", SimpleNamespace(tasks=SimpleNamespace(get_task=get_task)))

        page = SimpleNamespace(url="https://customer.auth0.com/callback", goto=fake_goto, fill=fake_fill)
        page.context = MagicMock()
        script_page = ScriptSkyvernPage.__new__(ScriptSkyvernPage)
        script_page.page = page
        module._set_scraped_page(script_page, SimpleNamespace(_browser_state=None))
        return script_page, state

    @staticmethod
    def _with_context():
        from skyvern.forge.sdk.core import skyvern_context

        skyvern_context.set(
            skyvern_context.SkyvernContext(
                organization_id="org_1",
                workflow_run_id="wr_1",
                task_id="task_1",
                otp_request_id="otpr_script_magic_link",
            )
        )
        return skyvern_context

    @pytest.mark.asyncio
    async def test_navigates_to_the_polled_link_without_filling_it(self, monkeypatch) -> None:
        from skyvern.core.script_generations import script_skyvern_page as module
        from skyvern.forge.sdk.schemas.totp_codes import OTPType
        from skyvern.services.otp_service import OTPValue

        link = "https://portal.example.com/verify?token=" + "s" * 400
        script_page, state = self._install(monkeypatch, OTPValue(value=link, type=OTPType.MAGIC_LINK))
        browser_contexts: list[object] = []
        original_navigate = module.navigate_with_retry

        async def capture_navigation(**kwargs: Any) -> Any:
            browser_contexts.append(kwargs["browser_context"])
            return await original_navigate(**kwargs)

        monkeypatch.setattr(module, "navigate_with_retry", capture_navigation)

        ctx = self._with_context()
        try:
            await script_page.magic_link(totp_identifier="inbox@example.com")
        finally:
            ctx.reset()

        assert state["polled_with"]["expected_otp_type"] is OTPType.MAGIC_LINK
        assert state["polled_with"]["otp_request_id"] == "otpr_script_magic_link"
        assert state["polled_with"]["task_url"] == "https://portal.example.com/login"
        assert script_page.page.url == "https://customer.auth0.com/callback"
        assert state["navigations"] == [link]
        assert state["fills"] == []
        assert browser_contexts == [script_page.page.context]
        # The anchor sits one grace interval behind now (naive UTC), so an email that landed
        # while the triggering click was still settling stays visible to the poll.
        from datetime import datetime, timezone

        from skyvern.services.otp_service import MAGIC_LINK_ANCHOR_GRACE

        anchor = state["polled_with"]["created_after"]
        assert anchor.tzinfo is None
        expected_anchor = datetime.now(timezone.utc).replace(tzinfo=None) - MAGIC_LINK_ANCHOR_GRACE
        assert abs((anchor - expected_anchor).total_seconds()) < 30

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "native_close", [True, False], ids=["native_close_during_goto", "ordinary_navigation_error"]
    )
    async def test_link_navigation_stops_retrying_after_native_browser_loss(self, monkeypatch, native_close) -> None:
        from skyvern.core.script_generations import script_skyvern_page as module
        from skyvern.forge.sdk.schemas.totp_codes import OTPType
        from skyvern.services.otp_service import OTPValue

        link = "https://portal.example.com/verify?token=x"
        script_page, state = self._install(monkeypatch, OTPValue(value=link, type=OTPType.MAGIC_LINK))
        browser_state, context = run_bound_browser_state("wr_1")
        module._set_scraped_page(script_page, SimpleNamespace(_browser_state=browser_state))
        monkeypatch.setattr(navigation_module, "asyncio", ScopedAsyncio(sleep=AsyncMock()))

        async def goto(url, **kwargs):
            state["navigations"].append(url)
            if native_close:
                browser_state._on_browser_context_closed(context)
                raise PlaywrightError("Target page, context or browser has been closed")
            raise PlaywrightError("Timeout 30000ms exceeded.")

        script_page.page.goto = goto

        ctx = self._with_context()
        try:
            with pytest.raises(FailedToNavigateToUrl):
                await script_page.magic_link(totp_identifier="inbox@example.com")
        finally:
            ctx.reset()

        assert state["navigations"] == [link] * (1 if native_close else NAVIGATION_MAX_RETRY_TIME)

    @pytest.mark.asyncio
    async def test_a_returned_one_time_code_is_reported_not_navigated_to(self, monkeypatch) -> None:
        """A configured webhook answers without honouring expected_otp_type."""
        from skyvern.forge.sdk.schemas.totp_codes import OTPType
        from skyvern.services.otp_service import OTPValue

        script_page, state = self._install(monkeypatch, OTPValue(value="123456", type=OTPType.TOTP))

        ctx = self._with_context()
        try:
            with pytest.raises(RuntimeError, match="totp"):
                await script_page.magic_link(totp_identifier="inbox@example.com")
        finally:
            ctx.reset()

        assert state["navigations"] == []

    @pytest.mark.asyncio
    async def test_the_link_never_goes_through_render_template(self, monkeypatch) -> None:
        """The polled URL is opaque; rendering it would corrupt or expand its token."""
        from skyvern.forge.sdk.schemas.totp_codes import OTPType
        from skyvern.services.otp_service import OTPValue

        link = "https://portal.example.com/verify?token={{ not_a_template }}"
        script_page, state = self._install(monkeypatch, OTPValue(value=link, type=OTPType.MAGIC_LINK))

        ctx = self._with_context()
        try:
            await script_page.magic_link(totp_identifier="inbox@example.com")
        finally:
            ctx.reset()

        assert state["navigations"] == [link]
        assert link not in state["rendered"]
        assert "inbox@example.com" in state["rendered"]

    @pytest.mark.asyncio
    async def test_no_identifier_fails_closed_before_polling(self, monkeypatch) -> None:
        script_page, state = self._install(monkeypatch, None)

        ctx = self._with_context()
        try:
            with pytest.raises(RuntimeError, match="identifier"):
                await script_page.magic_link()
        finally:
            ctx.reset()

        assert state["polled_with"] == {}


class TestAiClickRunsRegisteredClickSetup:
    """SKY-13916: the cached-script AI click path must run the registered
    ActionHandler setup for the click action before dispatching the physical
    click, mirroring ActionHandler._handle_action. The setup carries the
    selected-state guard; bypassing it re-clicked an already-selected control.

    Any nonempty setup result is terminal, mirroring _handle_action (which
    returns early whenever setup yields results): a failure surfaces as
    SkyvernActionFailed and falls back to the raw selector when one exists; any
    other nonempty result suppresses the physical click and returns the resolved
    selector. Only an empty setup result proceeds to the physical click.

    SKY-14052: episode recording then splits on ``setup_performed``. A setup that
    physically performed the action records a setup-aware episode; a true
    desired-state no-op records nothing and discards any v3 parent row.
    """

    _MODULE = "skyvern.core.script_generations.real_skyvern_page_ai"

    def _build_page_ai(self):
        page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
        page_ai._maybe_run_v3_midrun = AsyncMock(return_value=(None, False))
        page_ai._refresh_scraped_page = AsyncMock()
        page_ai._record_element_fallback_episode = AsyncMock()
        page_ai.current_label = None
        scraped = MagicMock()
        scraped.build_element_tree.return_value = "tree"
        page_ai.scraped_page = scraped
        page = MagicMock()
        page.url = "https://example.com"
        locator = MagicMock()
        locator.click = AsyncMock()
        page.locator.return_value = locator
        page_ai.page = page
        return page_ai, locator

    @staticmethod
    def _context() -> SkyvernContext:
        # The real dataclass, not a SimpleNamespace: _patched replaces the shared
        # skyvern_context.current, so the structlog processor reads this object too and a
        # partial stand-in raises AttributeError on whatever field it happens to lack.
        return SkyvernContext(
            organization_id="org_1",
            task_id="task_1",
            step_id="step_1",
            workflow_run_id="wr_1",
            workflow_permanent_id="wpid_1",
            script_revision_id="rev_1",
            code_version=2,
            prompt="goal",
        )

    @contextlib.contextmanager
    def _patched(self, *, setup_result, handle_result):
        ctx = self._context()
        fake_action = MagicMock()
        fake_action.action_type = ActionType.CLICK
        fake_action.get_xpath.return_value = "//button[@id='x']"

        fake_setup = AsyncMock(return_value=setup_result) if setup_result is not None else None
        handle_spy = AsyncMock(return_value=handle_result)
        llm_handler = AsyncMock(return_value={"actions": [{"element_id": "e1"}]})
        registry = {ActionType.CLICK: fake_setup} if fake_setup is not None else {}

        m = self._MODULE
        with contextlib.ExitStack() as stack:
            enter = stack.enter_context
            enter(patch(f"{m}.skyvern_context.ensure_context", return_value=ctx))
            enter(patch(f"{m}.skyvern_context.current", return_value=ctx))
            enter(
                patch(
                    f"{m}.app.DATABASE.tasks.get_step",
                    new=AsyncMock(return_value=SimpleNamespace(step_id="step_1", order=0)),
                )
            )
            enter(
                patch(
                    f"{m}.app.DATABASE.tasks.get_task",
                    new=AsyncMock(return_value=SimpleNamespace(task_id="task_1")),
                )
            )
            enter(patch(f"{m}.prompt_engine.load_prompt", return_value="p"))
            enter(patch(f"{m}._resolve_assist_llm_handler", new=AsyncMock(return_value=llm_handler)))
            enter(patch(f"{m}.parse_actions", return_value=[fake_action]))
            enter(patch(f"{m}.handle_click_action", new=handle_spy))
            enter(patch.dict(ActionHandler._setup_action_types, registry, clear=True))
            yield SimpleNamespace(fake_action=fake_action, fake_setup=fake_setup, handle_spy=handle_spy)

    @pytest.mark.asyncio
    async def test_abort_from_setup_suppresses_physical_click(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[ActionAbort()], handle_result=[ActionSuccess()]) as spies:
            result = await page_ai.ai_click(selector="#btn", intention="toggle owner")

        spies.fake_setup.assert_awaited_once()
        spies.handle_spy.assert_not_awaited()
        # A suppressed (no-op) click is not a selector miss: it must not record a
        # corrective fallback episode, or the reviewer would rewrite a click that
        # deliberately did nothing.
        page_ai._record_element_fallback_episode.assert_not_awaited()
        assert result == "xpath=//button[@id='x']"

    @pytest.mark.asyncio
    async def test_success_from_setup_suppresses_physical_click(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[ActionSuccess()], handle_result=[ActionSuccess()]) as spies:
            result = await page_ai.ai_click(selector="#btn", intention="submit")

        spies.fake_setup.assert_awaited_once()
        spies.handle_spy.assert_not_awaited()
        page_ai._record_element_fallback_episode.assert_not_awaited()
        assert result == "xpath=//button[@id='x']"

    @pytest.mark.asyncio
    async def test_empty_setup_runs_physical_click_once(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[], handle_result=[ActionSuccess()]) as spies:
            await page_ai.ai_click(selector="#btn", intention="submit")

        spies.fake_setup.assert_awaited_once()
        spies.handle_spy.assert_awaited_once()
        # A real physical click on the AI-found element still records the fallback episode.
        page_ai._record_element_fallback_episode.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_registered_setup_runs_physical_click_once(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=None, handle_result=[ActionSuccess()]) as spies:
            await page_ai.ai_click(selector="#btn", intention="submit")

        spies.handle_spy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_performed_abort_from_setup_records_a_setup_aware_episode(self):
        # SKY-14052: a setup branch that physically performed the click (a site-specific click
        # transport, a checkbox/toggle state set) is a real selector miss, so the reviewer must
        # get the episode -- flagged so it cannot repair the call into a raw selector click.
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[ActionAbort(setup_performed=True)], handle_result=[ActionSuccess()]) as spies:
            result = await page_ai.ai_click(selector="#btn", intention="check the agreement box")

        spies.handle_spy.assert_not_awaited()
        page_ai._record_element_fallback_episode.assert_awaited_once()
        assert page_ai._record_element_fallback_episode.await_args.kwargs["setup_performed"] is True
        assert result == "xpath=//button[@id='x']"

    @pytest.mark.asyncio
    async def test_performed_success_from_setup_records_a_setup_aware_episode(self):
        # The hCaptcha login setup performs the click and returns ActionSuccess.
        page_ai, _locator = self._build_page_ai()
        with self._patched(
            setup_result=[ActionSuccess(setup_performed=True)], handle_result=[ActionSuccess()]
        ) as spies:
            await page_ai.ai_click(selector="#btn", intention="sign in")

        spies.handle_spy.assert_not_awaited()
        page_ai._record_element_fallback_episode.assert_awaited_once()
        assert page_ai._record_element_fallback_episode.await_args.kwargs["setup_performed"] is True

    @pytest.mark.asyncio
    async def test_ordinary_click_records_an_episode_without_setup_semantics(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[], handle_result=[ActionSuccess()]):
            await page_ai.ai_click(selector="#btn", intention="submit")

        page_ai._record_element_fallback_episode.assert_awaited_once()
        assert page_ai._record_element_fallback_episode.await_args.kwargs["setup_performed"] is False

    @pytest.mark.asyncio
    async def test_noop_setup_discards_the_v3_parent_episode(self):
        # Class-B parent-row hygiene: v3 created the episode row before falling through. A true
        # desired-state no-op records nothing, so that row would linger with no agent data.
        page_ai, _locator = self._build_page_ai()
        page_ai._maybe_run_v3_midrun = AsyncMock(return_value=("ep_1", False))
        delete_spy = AsyncMock()
        with self._patched(setup_result=[ActionAbort()], handle_result=[ActionSuccess()]):
            with patch(f"{self._MODULE}.app.DATABASE.scripts.delete_fallback_episode", new=delete_spy):
                await page_ai.ai_click(selector="#btn", intention="toggle owner")

        page_ai._record_element_fallback_episode.assert_not_awaited()
        delete_spy.assert_awaited_once_with(episode_id="ep_1", organization_id="org_1")

    @pytest.mark.asyncio
    async def test_noop_setup_without_a_v3_parent_episode_deletes_nothing(self):
        page_ai, _locator = self._build_page_ai()
        delete_spy = AsyncMock()
        with self._patched(setup_result=[ActionAbort()], handle_result=[ActionSuccess()]):
            with patch(f"{self._MODULE}.app.DATABASE.scripts.delete_fallback_episode", new=delete_spy):
                await page_ai.ai_click(selector="#btn", intention="toggle owner")

        delete_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_performed_setup_keeps_the_v3_parent_episode(self):
        # The recorder updates the existing row instead; deleting it would drop the repair signal.
        page_ai, _locator = self._build_page_ai()
        page_ai._maybe_run_v3_midrun = AsyncMock(return_value=("ep_1", False))
        delete_spy = AsyncMock()
        with self._patched(setup_result=[ActionAbort(setup_performed=True)], handle_result=[ActionSuccess()]):
            with patch(f"{self._MODULE}.app.DATABASE.scripts.delete_fallback_episode", new=delete_spy):
                await page_ai.ai_click(selector="#btn", intention="check the agreement box")

        delete_spy.assert_not_awaited()
        assert page_ai._record_element_fallback_episode.await_args.kwargs["v3_parent_episode_id"] == "ep_1"

    @pytest.mark.parametrize("handle_result", [[ActionAbort()], [ActionAbort(desired_state_reached=True)]])
    @pytest.mark.asyncio
    async def test_handle_click_action_desired_state_noop_discards_the_v3_parent_episode(self, handle_result):
        # SKY-14052: handle_click_action's own ClickContext.desired_state guard can suppress the
        # click with an ActionAbort the same way a registered per-site setup does, but it arrives
        # via `handle_result`, not `setup_result` (no per-site setup is registered here). It must
        # get the same no-op treatment: no corrective episode, and any v3 parent row discarded.
        page_ai, _locator = self._build_page_ai()
        page_ai._maybe_run_v3_midrun = AsyncMock(return_value=("ep_1", False))
        delete_spy = AsyncMock()
        with self._patched(setup_result=None, handle_result=handle_result) as spies:
            with patch(f"{self._MODULE}.app.DATABASE.scripts.delete_fallback_episode", new=delete_spy):
                result = await page_ai.ai_click(selector="#btn", intention="toggle owner")

        spies.handle_spy.assert_awaited_once()
        page_ai._record_element_fallback_episode.assert_not_awaited()
        delete_spy.assert_awaited_once_with(episode_id="ep_1", organization_id="org_1")
        assert result == "xpath=//button[@id='x']"

    @pytest.mark.asyncio
    async def test_setup_failure_falls_back_to_selector(self):
        page_ai, locator = self._build_page_ai()
        with self._patched(setup_result=[ActionFailure(Exception("boom"))], handle_result=[ActionSuccess()]) as spies:
            result = await page_ai.ai_click(selector="#btn", intention="submit")

        spies.handle_spy.assert_not_awaited()
        locator.click.assert_awaited_once()
        assert result == "#btn"

    @pytest.mark.asyncio
    async def test_setup_failure_without_selector_raises(self):
        page_ai, _locator = self._build_page_ai()
        with self._patched(setup_result=[ActionFailure(Exception("boom"))], handle_result=[ActionSuccess()]) as spies:
            with pytest.raises(SkyvernActionFailed):
                await page_ai.ai_click(selector=None, intention="submit")

        spies.handle_spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_setup_performed_failure_raises_instead_of_retrying_raw_click(self):
        # SKY-14052: a setup that already performed the interaction (e.g. a login click before
        # its hCaptcha wait failed) must not have that failure silently swallowed and retried as
        # a raw selector click -- that would repeat the side effect (resubmit a form, re-trigger
        # a download) instead of recovering from it.
        page_ai, locator = self._build_page_ai()
        with self._patched(
            setup_result=[ActionFailure(Exception("boom"), setup_performed=True)],
            handle_result=[ActionSuccess()],
        ) as spies:
            with pytest.raises(SkyvernActionFailed):
                await page_ai.ai_click(selector="#btn", intention="sign in")

        spies.handle_spy.assert_not_awaited()
        locator.click.assert_not_awaited()


class TestAiActAppliesDesiredStateGuard:
    """SKY-13916: ai_act routes a CLICK straight to the shared handle_click_action,
    which now owns the level-triggered ``desired_state`` guard. So the cached
    ai_act path must not re-click a control that already holds the desired state --
    without any click-setup bridge of its own."""

    _MODULE = "skyvern.core.script_generations.real_skyvern_page_ai"

    def _build_page_ai(self):
        page_ai = RealSkyvernPageAi.__new__(RealSkyvernPageAi)
        page_ai._refresh_scraped_page = AsyncMock()
        scraped = MagicMock()
        scraped.build_element_tree.return_value = "tree"
        scraped.support_economy_elements_tree.return_value = False
        page_ai.scraped_page = scraped
        page = MagicMock()
        page.url = "https://example.test/page"
        page.evaluate = AsyncMock(return_value=False)
        page_ai.page = page
        return page_ai

    @staticmethod
    def _already_selected_element():
        element = MagicMock()
        element.get_id.return_value = "control"
        element.get_tag_name.return_value = "div"
        element.get_attr = AsyncMock(return_value="true")
        element.is_disabled = AsyncMock(return_value=False)
        element.scroll_into_view = AsyncMock()
        element.get_element_handler = AsyncMock(return_value=MagicMock())
        element.has_attr = AsyncMock(return_value=False)
        element.get_frame.return_value = MagicMock()
        return element

    @pytest.mark.asyncio
    async def test_ai_act_click_suppresses_already_satisfied_state(self):
        from skyvern.webeye.actions import handler
        from skyvern.webeye.actions.actions import ClickAction, ClickContext

        page_ai = self._build_page_ai()
        ctx = SimpleNamespace(
            organization_id="org_1",
            task_id="task_1",
            step_id="step_1",
            tz_info=None,
            prompt="goal",
            current_step_actions=None,
        )
        task = SimpleNamespace(task_id="task_1", workflow_run_id="wr_1", organization_id="org_1")
        step = SimpleNamespace(step_id="step_1", order=0)
        infer_handler = AsyncMock(
            return_value={"inferred_actions": [{"action_type": "CLICK", "confidence_float": 0.9}]}
        )
        click_handler = AsyncMock(return_value={"actions": [{"element_id": "control"}]})
        action = ClickAction(element_id="control", click_context=ClickContext(desired_state=True))

        dom = MagicMock()
        dom.get_skyvern_element_by_id = AsyncMock(return_value=self._already_selected_element())
        chain = AsyncMock(return_value=[ActionSuccess()])
        incremental = MagicMock()
        incremental.start_listen_dom_increment = AsyncMock()
        incremental.stop_listen_dom_increment = AsyncMock()

        m = self._MODULE
        with (
            patch(f"{m}.skyvern_context.ensure_context", return_value=ctx),
            patch(f"{m}.app.DATABASE.tasks.get_task", new=AsyncMock(return_value=task)),
            patch(f"{m}.app.DATABASE.tasks.get_step", new=AsyncMock(return_value=step)),
            patch(f"{m}.prompt_engine.load_prompt", return_value="p"),
            patch(f"{m}._resolve_assist_llm_handler", new=AsyncMock(side_effect=[infer_handler, click_handler])),
            patch(f"{m}.parse_actions", return_value=[action]),
            patch.object(handler, "DomUtil", return_value=dom),
            patch.object(handler, "get_or_create_wait_config", new=AsyncMock(return_value=None)),
            patch.object(handler.asyncio, "sleep", new=AsyncMock()),
            patch.object(handler, "chain_click", new=chain),
            patch.object(handler, "resolve_engine_selection_for_task", MagicMock(return_value=None)),
            patch.object(handler.SkyvernFrame, "create_instance", new=AsyncMock(return_value=MagicMock())),
            patch.object(handler, "IncrementalScrapePage", return_value=incremental),
            patch.object(handler, "handle_sequential_click_for_dropdown", new=AsyncMock(return_value=None)),
        ):
            await page_ai.ai_act("toggle the owner on")

        # The control already reads selected, so handle_click_action must suppress the
        # physical click; ai_act neither dispatches a click nor raises.
        chain.assert_not_awaited()


class TestCachedClickDesiredState:
    """SKY-14051: a generated cached click carries the recording's level-triggered toggle intent.

    Every selector-first path — the primary click, the escape-dismiss retry, and the tail click —
    reads the control's live state first and suppresses a click that would toggle an
    already-satisfied control back off. An unreadable state falls open to exactly one ordinary
    click, and ``mode="direct"`` stays a raw Playwright click.
    """

    @staticmethod
    def _clicks(locator: _RecordingLocator) -> list[tuple[str, str | None]]:
        return [recorded for recorded in locator.calls if recorded[0] == "click"]

    @pytest.fixture(autouse=True)
    def _ai_click(self, mock_ai):
        mock_ai.ai_click = AsyncMock(return_value="#ai-picked")
        return mock_ai.ai_click

    @pytest.mark.asyncio
    @pytest.mark.parametrize("desired_state", [True, False])
    async def test_matching_state_suppresses_the_primary_click(self, mock_ai, desired_state: bool):
        locator = _RecordingLocator(selected_states=[desired_state])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=desired_state)

        assert result == "#toggle"
        assert self._clicks(locator) == []
        mock_ai.ai_click.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("desired_state", [True, False])
    async def test_mismatched_state_clicks_exactly_once(self, mock_ai, desired_state: bool):
        locator = _RecordingLocator(selected_states=[not desired_state])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=desired_state)

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]

    @pytest.mark.asyncio
    async def test_unreadable_state_clicks_exactly_once(self, mock_ai):
        locator = _RecordingLocator(selected_states=[None])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True)

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]

    @pytest.mark.asyncio
    async def test_a_failed_state_read_falls_open_to_one_click(self, mock_ai):
        locator = _RecordingLocator(evaluate_error=RuntimeError("element is not attached"))
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True)

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]

    @pytest.mark.asyncio
    async def test_legacy_call_without_desired_state_never_reads_state(self, mock_ai):
        # Existing cached scripts carry no desired_state; they must keep their edge-triggered click
        # without paying for a live read.
        locator = _RecordingLocator(selected_states=[True])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it")

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]
        assert ("evaluate", None) not in locator.calls

    @pytest.mark.asyncio
    async def test_desired_state_never_reaches_playwright(self, mock_ai):
        locator = _RecordingLocator(selected_states=[False])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True, force=True)

        assert locator.click_kwargs == [{"timeout": settings.BROWSER_ACTION_TIMEOUT_MS, "force": True}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip_element_prep", [True, False])
    async def test_state_read_shares_the_clicks_timeout_budget(self, mock_ai, skip_element_prep: bool):
        # On the prep opt-out path the locator was never waited on, so an unbounded read would stall
        # a missing selector well past the caller's budget before falling open.
        locator = _RecordingLocator(selected_states=[False])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        await skyvern_page.click(
            "#toggle",
            prompt="toggle it",
            desired_state=True,
            timeout=1234,
            _skip_element_prep=skip_element_prep,
        )

        assert locator.evaluate_kwargs == [{"timeout": 1234}]

    @pytest.mark.asyncio
    async def test_escape_retry_suppresses_when_the_first_click_already_reached_the_state(self, mock_ai):
        # The primary click dispatched and toggled the control before raising, so the retry after
        # dismissing the overlay would toggle it straight back off.
        locator = _RecordingLocator(
            click_error=PlaywrightTimeoutError("<div class='overlay'></div> intercepts pointer events"),
            selected_states=[False, True],
        )
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
            result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True)

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]
        mock_ai.ai_click.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_escape_retry_still_clicks_once_when_the_state_is_unchanged(self, mock_ai):
        locator = _RecordingLocator(
            click_error=PlaywrightTimeoutError("<div class='overlay'></div> intercepts pointer events"),
            selected_states=[False, False],
        )
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
            await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True)

        assert self._clicks(locator) == [("click", None), ("click", None)]

    @pytest.mark.asyncio
    async def test_a_failing_selector_still_falls_back_to_ai(self, mock_ai):
        locator = _RecordingLocator(
            click_error=PlaywrightTimeoutError("Timeout 5000ms exceeded."),
            selected_states=[False, False],
        )
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        with patch("skyvern.core.script_generations.skyvern_page.asyncio.sleep", new_callable=AsyncMock):
            result = await skyvern_page.click("#toggle", prompt="toggle it", desired_state=True)

        assert result == "#ai-picked"
        mock_ai.ai_click.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("desired_state", [True, False, None])
    async def test_proactive_path_always_invokes_ai_regardless_of_desired_state(
        self, mock_ai, desired_state: bool | None
    ):
        # ai='proactive' must ALWAYS invoke the LLM when a selector is present (the documented
        # contract in validate_proactive_misuse) even when the caller passes desired_state and the
        # resolved selector already matches it locally. A local short-circuit here would trust a
        # recorded, purely positional xpath (skyvern/webeye/scraper/domUtils.js) to decide whether
        # the *intended* control is already satisfied -- but a stale/positional xpath can resolve
        # to a *different* element that happens to already hold the same state, silently no-op'ing
        # on the real target while reporting success. ai_click resolves the element fresh instead.
        locator = _RecordingLocator(selected_states=[True, True])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", prompt="toggle it", ai="proactive", desired_state=desired_state)

        assert result == "#ai-picked"
        assert self._clicks(locator) == []
        assert ("evaluate", None) not in locator.calls
        mock_ai.ai_click.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("desired_state", [True, False])
    async def test_tail_click_path_honors_desired_state(self, mock_ai, desired_state: bool):
        locator = _RecordingLocator(selected_states=[desired_state])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", ai=None, desired_state=desired_state)

        assert result == "#toggle"
        assert self._clicks(locator) == []

    @pytest.mark.asyncio
    async def test_tail_click_path_clicks_once_on_a_mismatch(self, mock_ai):
        locator = _RecordingLocator(selected_states=[False])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        await skyvern_page.click("#toggle", ai=None, desired_state=True)

        assert self._clicks(locator) == [("click", None)]

    @pytest.mark.asyncio
    async def test_direct_mode_stays_a_raw_click(self, mock_ai):
        locator = _RecordingLocator(selected_states=[True])
        skyvern_page = _skyvern_page_with_locator(mock_ai, locator)

        result = await skyvern_page.click("#toggle", mode="direct", desired_state=True)

        assert result == "#toggle"
        assert self._clicks(locator) == [("click", None)]
        assert ("evaluate", None) not in locator.calls
        assert locator.click_kwargs == [{"timeout": settings.BROWSER_ACTION_TIMEOUT_MS}]


def test_locator_scope_refuses_a_skycdp_frame_owned_by_another_page(mock_ai):
    skyvern_page = _skyvern_page_with_locator(mock_ai, _RecordingLocator())
    skyvern_page._working_frame = CdpFrame(MagicMock(), "frame-1", url="https://pay.example.com/checkout")

    with pytest.raises(StaleFrameSelectionError):
        skyvern_page.locator_scope.locator("#card")


def test_locator_scope_accepts_a_skycdp_frame_owned_by_this_page(mock_ai):
    skyvern_page = _skyvern_page_with_locator(mock_ai, _RecordingLocator())
    frame = CdpFrame(skyvern_page.page, "frame-1", url="https://pay.example.com/checkout")
    skyvern_page._working_frame = frame

    assert skyvern_page.locator_scope is frame


class _UnownedFrame:
    def __init__(self) -> None:
        self.page = MagicMock()
        self.name = "checkout"
        self.url = "https://pay.example.com/checkout"


def _page_with_unowned_frame(mock_ai) -> SkyvernPage:
    skyvern_page = _skyvern_page_with_locator(mock_ai, _RecordingLocator())
    skyvern_page._working_frame = _UnownedFrame()
    return skyvern_page


_TEXT_FIELD = {"selector": "#name", "type": "text", "tag": "input", "label": "Name"}
_RADIO_GROUP_FIELD = {
    "selector": "#q",
    "type": "radio_group",
    "tag": "input",
    "label": "Q",
    "options": [{"label": "Yes", "selector": "#yes"}],
}
_FILE_FIELD = {"selector": "#cv", "type": "file", "tag": "input", "name": "resume"}


@pytest.mark.parametrize(
    "action",
    [
        lambda page: page.fill_autocomplete(selector="#city", value="Paris"),
        lambda page: page.fill(selector="#name", value="Ada"),
        lambda page: page.upload_file(selector="#cv", files="https://example.com/cv.pdf"),
        lambda page: page.select_option(selector="#country", value="FR"),
        lambda page: page.fill_from_mapping([_TEXT_FIELD], {0: "Ada"}),
        lambda page: page._fill_with_planned_value(_TEXT_FIELD, "Ada", None),
        lambda page: page.fill_from_mapping([_RADIO_GROUP_FIELD], {0: "Maybe"}),
        lambda page: page.fill_from_mapping([_FILE_FIELD], {}, {"resume": "https://example.com/cv.pdf"}),
        lambda page: page._fill_matched_field(_TEXT_FIELD, {"action": "fill"}, None),
        lambda page: page._fill_unknown_field(_TEXT_FIELD, "Fill out the form"),
        lambda page: page._find_autocomplete_options(),
    ],
    ids=[
        "fill_autocomplete",
        "fill",
        "upload_file",
        "select_option",
        "fill_from_mapping_text",
        "fill_with_planned_value",
        "fill_from_mapping_group_ai_fallback",
        "fill_from_mapping_file_pass",
        "fill_matched_field",
        "fill_unknown_field",
        "find_autocomplete_options",
    ],
)
@pytest.mark.asyncio
async def test_frame_scoped_write_propagates_the_stale_frame_refusal(mock_ai, action):
    page = _page_with_unowned_frame(mock_ai)

    with patch(
        "skyvern.core.script_generations.skyvern_page.download_file_from_url",
        AsyncMock(return_value="/tmp/cv.pdf"),
    ):
        with pytest.raises(StaleFrameSelectionError):
            await action(page)


@pytest.mark.asyncio
async def test_structural_validate_propagates_the_stale_frame_refusal(mock_ai):
    page = _page_with_unowned_frame(mock_ai)
    page.page.evaluate = AsyncMock(return_value=[])

    with pytest.raises(StaleFrameSelectionError):
        await page.structural_validate()


class _StealFocusOnSelectLocator(_RecordingLocator):
    def __init__(self, scope: _RecordingLocatorScope) -> None:
        super().__init__()
        self._scope = scope

    async def select_option(self, *_args: object, **_kwargs: object) -> None:
        self._scope.page = MagicMock()
        raise RuntimeError("no option matched")


@pytest.mark.asyncio
async def test_post_fill_validation_propagates_a_mid_action_stale_frame_refusal(mock_ai):
    page = _skyvern_page_with_locator(mock_ai, _RecordingLocator())
    field = {
        "selector": "#name",
        "type": "text",
        "tag": "input",
        "label": "Name",
        "_format_hint": "short text",
    }

    async def _steal_focus_after_filling(*_args: object, **_kwargs: object) -> None:
        page.working_frame.page = MagicMock()

    with patch.object(SkyvernPage, "fill", AsyncMock(side_effect=_steal_focus_after_filling)):
        with pytest.raises(StaleFrameSelectionError):
            await page._fill_with_planned_value(field, "Ada", None)


@pytest.mark.asyncio
async def test_select_ai_fallback_propagates_a_mid_action_stale_frame_refusal(mock_ai):
    page = _skyvern_page_with_locator(mock_ai, _RecordingLocator())
    scope = page.working_frame
    scope._locator = _StealFocusOnSelectLocator(scope)
    field = {"selector": "#country", "type": "select-one", "tag": "select", "label": "Country"}

    with pytest.raises(StaleFrameSelectionError):
        await page.fill_from_mapping([field], {0: "France"})


@pytest.mark.asyncio
@pytest.mark.parametrize("organization_source", ["api_key", "embedded", "none"])
async def test_library_page_reads_response_snapshot_with_trusted_organization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, organization_source: str
) -> None:
    monkeypatch.setattr(settings, "ENV", "local")
    monkeypatch.setattr(skyvern_context, "_context", ContextVar("test_context", default=None))
    download_dir = tmp_path / "live_downloads"
    download_dir.mkdir()
    live_file = download_dir / "report.pdf"
    live_file.write_bytes(b"attempt one")
    storage = LocalStorage(str(tmp_path / "artifacts"))
    rows: list[Artifact] = []

    async def find_artifact(*, uri: str, **kwargs):
        return next((row for row in rows if row.uri == uri), None)

    async def create_artifact(**kwargs):
        row = Artifact(**kwargs, created_at=datetime.now(UTC), modified_at=datetime.now(UTC))
        rows.append(row)
        return row

    fake_app = SimpleNamespace(
        STORAGE=storage,
        ARTIFACT_MANAGER=ArtifactManager(),
        DATABASE=SimpleNamespace(
            workflow_runs=SimpleNamespace(get_workflow_run=AsyncMock(return_value=None)),
            workflow_run_attempts=SimpleNamespace(get_attempts=AsyncMock(return_value=[])),
            artifacts=SimpleNamespace(
                list_artifacts_for_run_by_type=AsyncMock(side_effect=lambda **kwargs: list(rows)),
                find_download_artifact=find_artifact,
                create_artifact=create_artifact,
            ),
        ),
    )
    for module in (artifact_manager_module, storage_base_module, local_storage_module, workflow_service_module):
        monkeypatch.setattr(module, "app", fake_app)
    monkeypatch.setattr(local_storage_module, "get_download_dir", lambda **kwargs: str(download_dir))
    await storage.save_downloaded_files(organization_id="o_1", run_id="wr_1", attempt_number=1)
    _, urls = await WorkflowService()._fetch_downloaded_files(
        SimpleNamespace(workflow_run_id="wr_1", organization_id="o_1"), task_v2=None
    )
    assert urls == [rows[0].uri]
    snapshot_url = urls[0]
    live_file.write_bytes(b"attempt two")

    def authenticate(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/organizations/me"
        if request.headers.get("x-api-key") != "test-api-key":
            return httpx.Response(401)
        return httpx.Response(200, json={"organization_id": "o_1"})

    transport: httpx.AsyncBaseTransport = httpx.MockTransport(authenticate)
    if organization_source == "embedded":
        monkeypatch.setattr(settings, "OTEL_ENABLED", False)
        monkeypatch.setattr(api_app_module, "start_forge_app", lambda **_kwargs: SimpleNamespace(setup_api_app=None))
        api = api_app_module.create_api_app()

        async def authenticated_org() -> Organization:
            organization = Organization(
                organization_id="o_1",
                organization_name="Test organization",
                created_at=datetime.now(UTC),
                modified_at=datetime.now(UTC),
            )
            org_auth_service.apply_request_org_context(organization)
            return organization

        api.dependency_overrides[org_auth_service.get_current_org] = authenticated_org
        transport = httpx.ASGITransport(app=api)

    async with httpx.AsyncClient(transport=transport) as http_client:
        if organization_source == "embedded":
            http_client.headers["x-api-key"] = "test-api-key"
            monkeypatch.setattr(embedded_server_module, "create_embedded_server", lambda **kwargs: http_client)
            sdk = Skyvern.local(use_in_memory_db=True)
        else:
            sdk = Skyvern(
                api_key="test-api-key" if organization_source == "api_key" else "",
                base_url="https://api.example.test",
                httpx_client=http_client,
            )
        uploaded_bytes: list[bytes] = []

        async def set_input_files(path: str, **kwargs) -> None:
            uploaded_bytes.append(Path(path).read_bytes())

        raw_page = create_mock_page()
        raw_page.locator = MagicMock(return_value=SimpleNamespace(set_input_files=set_input_files))
        with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
            page = SkyvernBrowserPage(SimpleNamespace(skyvern=sdk), raw_page)

        if organization_source == "none":
            with pytest.raises(PermissionError):
                await page.download_file(download_url=snapshot_url)
            with pytest.raises(PermissionError):
                await page.upload_file(selector="#file", files=snapshot_url, ai=None)
            assert uploaded_bytes == []
            return

        context = SkyvernContext()
        skyvern_context.set(context)
        downloaded_path = await page.download_file(download_url=snapshot_url)
        assert Path(downloaded_path).read_bytes() == b"attempt one"
        await page.upload_file(selector="#file", files=snapshot_url)
        await page.upload_file(selector="#file", files=snapshot_url, ai=None)
        assert uploaded_bytes == [b"attempt one", b"attempt one"]
        assert skyvern_context.current() is context
        assert context.organization_id is None
        assert context.request_id is None

        context = SkyvernContext()
        skyvern_context.set(context)
        downloaded_path = await page.download_file(download_url=snapshot_url)
        assert Path(downloaded_path).read_bytes() == b"attempt one"
        await page.upload_file(selector="#file", files=snapshot_url, ai=None)
        assert uploaded_bytes[-1] == b"attempt one"
        assert skyvern_context.current() is context

        context = SkyvernContext(organization_id="o_other")
        skyvern_context.set(context)
        with pytest.raises(PermissionError):
            await page.download_file(download_url=snapshot_url)
        with pytest.raises(PermissionError):
            await page.upload_file(selector="#file", files=snapshot_url, ai=None)
        assert skyvern_context.current() is context


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_failure", ["offline", "unauthorized"])
async def test_library_page_unscoped_files_skip_organization_lookup(
    monkeypatch: pytest.MonkeyPatch, legacy_download_uris: dict[str, str], lookup_failure: str
) -> None:
    monkeypatch.setattr(settings, "ENV", "local")
    monkeypatch.setattr(skyvern_context, "_context", ContextVar("test_context", default=None))
    requests: list[httpx.Request] = []

    def unavailable_api(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if lookup_failure == "offline":
            raise httpx.ConnectError("API unavailable", request=request)
        return httpx.Response(401)

    uploaded_bytes: list[bytes] = []

    async def set_input_files(path: str, **kwargs) -> None:
        uploaded_bytes.append(Path(path).read_bytes())

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable_api)) as http_client:
        sdk = Skyvern(api_key="test-api-key", base_url="https://api.example.test", httpx_client=http_client)
        raw_page = create_mock_page()
        raw_page.locator = MagicMock(return_value=SimpleNamespace(set_input_files=set_input_files))
        with patch("skyvern.core.script_generations.skyvern_page.Page.__init__", return_value=None):
            page = SkyvernBrowserPage(SimpleNamespace(skyvern=sdk), raw_page)
        url = legacy_download_uris["canonical"]
        local_path = await page.download_file(download_url=url)
        assert Path(local_path).read_text() == "STORMBREAKER-safe-body"
        for ai in ("fallback", None):
            await page.upload_file(selector="#file", files=url, ai=ai)
        assert uploaded_bytes == [b"STORMBREAKER-safe-body"] * 2
        assert await page._get_file_organization_id(files_module.parse_uri_to_path(url)) is None

        with patch(
            "skyvern.core.script_generations.skyvern_page.download_file_from_url",
            AsyncMock(return_value=local_path),
        ):
            for scheme in ("http", "https"):
                public_url = f"{scheme}://example.test/report.pdf"
                assert await page.download_file(download_url=public_url) == local_path
                for ai in ("fallback", None):
                    await page.upload_file(selector="#file", files=public_url, ai=ai)
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [2, 1, None, "lookup_error"])
async def test_click_progress_ignores_retained_partial_rename(tmp_path, mock_scraped_page, mock_ai, attempt) -> None:
    page = _make_script_page(mock_scraped_page, mock_ai)
    cutoff = datetime.fromtimestamp(200, tz=UTC)
    stale = tmp_path / "previous.pdf.crdownload"
    stale.write_bytes(b"old bytes")
    os.utime(stale, (100, 100))
    context = SkyvernContext(organization_id="o_test", workflow_run_id="wr_retry")

    async def click(_page):
        stale.rename(tmp_path / "previous.pdf")

    with (
        patch.object(
            storage_base_module,
            "resolve_download_attempt",
            new=AsyncMock(
                return_value=("wr_retry", attempt or 1, cutoff if attempt else None),
                side_effect=RuntimeError("lookup unavailable") if attempt == "lookup_error" else None,
            ),
        ),
        patch("skyvern.core.script_generations.script_skyvern_page.skyvern_context.current", return_value=context),
        patch(
            "skyvern.core.script_generations.script_skyvern_page.get_path_for_workflow_download_directory",
            return_value=tmp_path,
        ),
        patch.object(settings, "CACHED_ACTION_DELAY_SECONDS", 0),
        patch.object(page, "_wait_for_page_ready_before_action", new=AsyncMock()),
        patch.object(page, "_create_action_and_result_after_execution", new=AsyncMock()) as record,
        patch.object(page, "_create_screenshot_after_execution", new=AsyncMock()),
        patch.object(page, "_create_html_action_after_execution", new=AsyncMock()),
    ):
        await page._decorate_call(click, ActionType.CLICK)
    assert record.await_args.kwargs["download_triggered"] is (attempt != 2)
    assert record.await_args.kwargs["downloaded_files"] == (None if attempt == 2 else ["previous.pdf"])
    assert (tmp_path / "previous.pdf").stat().st_mtime == 100


@pytest.mark.asyncio
async def test_polled_script_code_is_registered_so_its_saved_row_is_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    import skyvern.core.script_generations.script_skyvern_page as module
    from skyvern.forge import app
    from skyvern.forge.sdk.schemas.totp_codes import OTPType
    from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager, WorkflowRunContext
    from skyvern.services.otp_service import OTPValue
    from skyvern.webeye.actions.actions import InputTextAction

    manager = WorkflowContextManager()
    manager.workflow_run_contexts["wr_1"] = WorkflowRunContext("title", "workflow-id", "permanent-id", "wr_1", None)
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", manager, raising=False)
    monkeypatch.setattr(module, "get_actual_value_of_parameter_if_secret", lambda _workflow_run_id, value: value)
    monkeypatch.setattr(module, "render_template", lambda value: value)
    polled_with: dict[str, object] = {}

    async def poll(**kwargs: object) -> OTPValue:
        polled_with.update(kwargs)
        return OTPValue(value="482913", type=OTPType.TOTP)

    monkeypatch.setattr(module, "poll_otp_value", poll)
    script_page = ScriptSkyvernPage.__new__(ScriptSkyvernPage)
    script_page.page = SimpleNamespace()

    with skyvern_context.scoped(
        SkyvernContext(
            organization_id="org_1",
            workflow_run_id="wr_1",
            task_id="tsk_1",
            otp_request_id="otpr_script_value",
        )
    ):
        value = await script_page.get_actual_value("", totp_identifier="inbox@example.com")
        codes = manager.get_one_time_codes_for_run("wr_1")

    typed = InputTextAction(element_id="otp", text=value, workflow_run_id="wr_1")
    assert value == "482913"
    assert polled_with["otp_request_id"] == "otpr_script_value"
    assert skyvern_context.action_for_multi_field_totp_persistence(typed, codes).totp_code_required
