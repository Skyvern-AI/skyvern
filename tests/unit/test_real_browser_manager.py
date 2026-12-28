"""
Tests for RealBrowserManager cache behavior (regression coverage for PR #9020).

PR #9020 introduced a regression where the self.pages cache check was gated
behind `if not browser_session_id:`, causing PBS workflow runs to skip the cache
on every call and re-invoke navigate_to_url() on every step.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from structlog.testing import capture_logs

from skyvern.exceptions import (
    BROWSER_CONNECTION_LOST_ERROR_CODE,
    BrowserSessionAlreadyOccupiedError,
    FailedToNavigateToUrl,
    MissingBrowserState,
    MissingBrowserStateForBrowserSession,
    WorkflowAttemptDispatchSuperseded,
)
from skyvern.forge import app as forge_app
from skyvern.forge.failure_classifier import SAVED_PROFILE_SIGNED_OUT_REASON_CODE, SIGN_IN_FORM_VISIBLE_REASON_CODE
from skyvern.forge.sdk.artifact.storage.recording_test_helpers import fake_prepared_recording
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.executor import run_liveness
from skyvern.forge.sdk.streaming import registries
from skyvern.forge.sdk.workflow import service as workflow_service_module
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsSource, build_timezone_receipt
from skyvern.schemas.runs import ProxyLocationInput
from skyvern.webeye import browser_settings_receipts, dialog_handler, real_browser_manager
from skyvern.webeye import real_browser_state as real_browser_state_module
from skyvern.webeye.browser_acquisition_sample import note_browser_runtime
from skyvern.webeye.browser_artifacts import (
    BrowserArtifacts,
    DownloadBinding,
    RecordingPrefixSnapshot,
    VideoArtifact,
)
from skyvern.webeye.browser_engine import (
    BrowserEngineBootstrapError,
    BrowserEngineMetadata,
    BrowserEngineSelection,
)
from skyvern.webeye.browser_factory import set_popup_video_listener
from skyvern.webeye.browser_retirement import BrowserStatePublicationRejected
from skyvern.webeye.browser_runtime_events import BrowserRuntimeLogContext
from skyvern.webeye.default_persistent_sessions_manager import DefaultPersistentSessionsManager
from skyvern.webeye.real_browser_manager import RealBrowserManager, _PersistentSessionLease
from skyvern.webeye.real_browser_state import RealBrowserState
from skyvern.webeye.utils.page import SkyvernFrame
from tests.unit._task_block_fakes import lost_browser_state, run_bound_browser_state
from tests.unit.forge_log_capture import capture_runtime_logs


def make_workflow_run(
    workflow_run_id: str,
    parent_workflow_run_id: str | None = None,
    organization_id: str = "org_test",
    browser_profile_id: str | None = None,
) -> MagicMock:
    wfr = MagicMock()
    wfr.workflow_run_id = workflow_run_id
    wfr.parent_workflow_run_id = parent_workflow_run_id
    wfr.organization_id = organization_id
    wfr.browser_profile_id = browser_profile_id
    wfr.proxy_location = None
    wfr.extra_http_headers = None
    wfr.browser_address = None
    wfr.browser_settings = None
    wfr.browser_settings_receipt = None
    return wfr


@contextmanager
def patch_browser_manager_app() -> Iterator[MagicMock]:
    with patch.object(real_browser_manager, "app") as mock_app:
        mock_app.AGENT_FUNCTION.enforce_workflow_run_credential_use = AsyncMock()
        mock_app.AGENT_FUNCTION.enforce_browser_session_credential_use = AsyncMock()
        yield mock_app


def configure_browser_context_acquired_hook(mock_app: MagicMock) -> None:
    mock_app.AGENT_FUNCTION.on_browser_context_acquired = AsyncMock()
    mock_app.DATABASE.browser_sessions.touch_last_activity = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow_owned", [True, False])
@pytest.mark.parametrize("session_id", [None, "session-owner"])
async def test_browser_runtime_event_acquire_identity(workflow_owned: bool, session_id: str | None) -> None:
    manager = RealBrowserManager()
    selection = _engine_sel("playwright")
    with (
        skyvern_context.scoped(SkyvernContext(run_id="unrelated-parent", browser_session_id="unrelated-session")),
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(remote_browser_session_id="vendor-session"), None)),
        ) as factory,
        capture_logs() as logs,
    ):
        await manager._create_browser_state(
            task_id="task-owner",
            engine_workflow_run_id="workflow-owner" if workflow_owned else None,
            browser_session_id=session_id,
        )
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["outcome"] == "success"
    assert events[0]["workflow_run_id"] == ("workflow-owner" if workflow_owned else None)
    assert events[0]["task_id"] == "task-owner"
    assert events[0]["browser_session_id"] == session_id
    assert events[0]["browser_engine"] == "playwright"
    assert factory.await_args.kwargs["workflow_run_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_succeeds", [True, False])
async def test_browser_runtime_event_acquire_reports_only_terminal_fallback(fallback_succeeds: bool) -> None:
    manager = RealBrowserManager()
    failure = RuntimeError("driver unavailable")
    fallback = _engine_sel("playwright", start=None if fallback_succeeds else AsyncMock(side_effect=failure))
    selection = _engine_sel("rustwright", boot_fallback=fallback, start=AsyncMock(side_effect=failure))
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        if fallback_succeeds:
            state = await manager._create_browser_state(workflow_run_id="workflow-owner")
            assert state.engine_selection is fallback
        else:
            with pytest.raises(RuntimeError) as raised:
                await manager._create_browser_state(workflow_run_id="workflow-owner")
            assert raised.value is failure
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["outcome"] == ("success" if fallback_succeeds else "failure")
    assert events[0]["workflow_run_id"] == "workflow-owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["workflow", "task", "session"])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("stage", ["driver", "context"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_acquisition_failure_retains_selected_engine_and_owner(
    owner: str, fallback: bool, stage: str, cancelled: bool
) -> None:
    manager = RealBrowserManager()
    workflow_id = "workflow-owner" if owner == "workflow" else None
    task_id = "task-owner" if owner != "session" else None
    owning = SkyvernContext(workflow_run_id=workflow_id, task_id=task_id, browser_session_id="session-owner")
    unrelated = SkyvernContext(workflow_run_id="unrelated-run", browser_session_id="unrelated-session")
    with skyvern_context.scoped(owning):
        runtime_context = (
            BrowserRuntimeLogContext(browser_session_id="session-owner")
            if owner == "session"
            else BrowserRuntimeLogContext.for_run(
                workflow_run_id=workflow_id, task_id=task_id, browser_session_id="session-owner"
            )
        )
    runtime_context = replace(runtime_context, browser_vendor="websocket")
    error = (asyncio.CancelledError if cancelled else RuntimeError)(
        "private failure wss://example.invalid/?token=hidden"
    )
    driver = MagicMock(stop=AsyncMock())
    starts: list[str] = []
    effective_engine = "playwright" if fallback else "rustwright"

    async def start() -> MagicMock:
        starts.append(effective_engine)
        if stage == "driver":
            raise error
        return driver

    async def bootstrap_failure() -> None:
        starts.append("rustwright")
        raise RuntimeError("private primary bootstrap failure")

    selection = _engine_sel(effective_engine, start=start)
    if fallback:
        selection = _engine_sel("rustwright", start=bootstrap_failure, boot_fallback=selection)
    with (
        skyvern_context.scoped(unrelated),
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=error)
        ),
        capture_runtime_logs() as logs,
    ):
        with pytest.raises(type(error)) as raised:
            await manager._create_browser_state(
                task_id=task_id,
                engine_workflow_run_id=workflow_id,
                browser_session_id="session-owner",
                runtime_event_context=runtime_context,
            )
        assert raised.value is error
        assert skyvern_context.current() is unrelated
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    event = events[0]
    assert event["browser_engine"] == effective_engine
    assert event["browser_vendor"] == "websocket"
    assert (event["workflow_run_id"], event["task_id"], event["browser_session_id"]) == (
        workflow_id,
        task_id,
        "session-owner",
    )
    assert event["outcome"] == "failure"
    assert event["reason"] == ("cancelled" if cancelled else "acquire_error")
    assert event["expected"] is cancelled
    assert starts == (["rustwright", "playwright"] if fallback else ["rustwright"])
    assert driver.stop.await_count == int(stage == "context")
    assert len([entry for entry in owning.log if entry.get("browser_runtime_event") == "acquire_result"]) == int(
        owner != "session"
    )
    assert not [entry for entry in unrelated.log if entry.get("browser_runtime_event")]
    assert not {"exc_info", "exception", "error", "url", "browser_address"} & event.keys()
    assert "private" not in str(event) and "example.invalid" not in str(event) and "token=hidden" not in str(event)


@pytest.mark.asyncio
async def test_browser_runtime_event_session_only_does_not_promote_other_ids() -> None:
    manager = RealBrowserManager()
    with (
        skyvern_context.scoped(SkyvernContext(run_id="parent", script_id="script", copilot_session_id="chat")),
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        await manager._create_browser_state(script_id="script", browser_session_id="session-owner")
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["workflow_run_id"] is None
    assert events[0]["task_id"] is None
    assert events[0]["browser_session_id"] == "session-owner"
    assert not events[0].get("run_id")


class _StopBeforeBrowserContext(Exception):
    pass


@pytest.mark.asyncio
async def test_browser_runtime_event_workflow_task_reuse_has_one_acquisition() -> None:
    manager = RealBrowserManager()
    state = RealBrowserState(pw=MagicMock(), browser_context=MagicMock())
    manager.pages["workflow-owner"] = state
    with patch_browser_manager_app() as mock_app, capture_logs() as logs:
        configure_browser_context_acquired_hook(mock_app)
        await manager.get_or_create_for_task(make_task("task-one", workflow_run_id="workflow-owner"))
        await manager.get_or_create_for_task(make_task("task-two", workflow_run_id="workflow-owner"))
        manager.pages["child-workflow"] = state
        await manager.get_or_create_for_task(make_task("child-task", workflow_run_id="child-workflow"))
        state._on_browser_context_closed(state.browser_context)
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert [entry["workflow_run_id"] for entry in events] == ["workflow-owner", "child-workflow"]
    ended = next(entry for entry in logs if entry.get("browser_runtime_event") == "runtime_ended")
    assert ended["workflow_run_id"] == "child-workflow"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["task", "workflow", "script"])
@pytest.mark.parametrize("outcome", ["cancel", "raise", "success"])
async def test_cached_acquisition_commits_runtime_owner_after_hook(entrypoint: str, outcome: str) -> None:
    manager = RealBrowserManager()
    context = MagicMock()
    context._impl_obj = SimpleNamespace(_closed=False, _close_was_called=False, _connection=None)
    previous = BrowserRuntimeLogContext(
        workflow_run_id="previous-workflow", task_id="previous-task", browser_session_id="session-owner"
    )
    state = RealBrowserState(pw=MagicMock(), browser_context=context, runtime_event_context=previous)
    state.record_browser_acquisition("attach")
    manager.pages["new-workflow"] = state
    manager.pages["new-script"] = state
    entered = asyncio.Event()
    release = asyncio.Event()
    error = RuntimeError("acquisition hook failed")

    async def hook(*args: object, **kwargs: object) -> None:
        entered.set()
        await release.wait()
        if outcome == "raise":
            raise error

    async def acquire() -> object:
        if entrypoint == "task":
            return await manager.get_or_create_for_task(
                make_task("new-task", workflow_run_id="new-workflow"), browser_session_id="session-owner"
            )
        if entrypoint == "workflow":
            return await manager.get_or_create_for_workflow_run(
                make_workflow_run("new-workflow"), browser_session_id="session-owner"
            )
        return await manager.get_or_create_for_script("new-script", browser_session_id="session-owner")

    with (
        skyvern_context.scoped(SkyvernContext(workflow_run_id="new-workflow", task_id="new-task")),
        patch_browser_manager_app() as mock_app,
        capture_logs() as logs,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.AGENT_FUNCTION.on_browser_context_acquired = hook
        acquisition = asyncio.create_task(acquire())
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            if outcome == "cancel":
                acquisition.cancel("acquisition cancelled")
                with pytest.raises(asyncio.CancelledError, match="acquisition cancelled"):
                    await acquisition
            else:
                release.set()
                if outcome == "raise":
                    with pytest.raises(RuntimeError) as raised:
                        await acquisition
                    assert raised.value is error
                else:
                    assert await acquisition is state
                    assert await acquire() is state
        finally:
            if not acquisition.done():
                acquisition.cancel()
            await asyncio.gather(acquisition, return_exceptions=True)
        assert manager.pages["new-workflow"] is state
        assert state.is_connected()
        state._on_browser_context_closed(context)
        state._on_browser_context_closed(context)
    acquisitions = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert len(acquisitions) == int(outcome == "success")
    if acquisitions:
        assert acquisitions[0]["workflow_run_id"] == "new-workflow"
        assert acquisitions[0]["task_id"] == (None if entrypoint == "workflow" else "new-task")
        assert acquisitions[0]["browser_session_id"] == "session-owner"
        assert acquisitions[0]["outcome"] == "success"
        assert acquisitions[0]["acquire_mode"] == "reuse"
    ended = [entry for entry in logs if entry.get("browser_runtime_event") == "runtime_ended"]
    assert len(ended) == 1
    assert ended[0]["workflow_run_id"] == ("new-workflow" if outcome == "success" else previous.workflow_run_id)
    assert ended[0]["task_id"] == (
        (None if entrypoint == "workflow" else "new-task") if outcome == "success" else previous.task_id
    )
    assert ended[0]["browser_session_id"] == "session-owner"
    if outcome != "success":
        assert state._runtime_event_context == previous


@pytest.mark.asyncio
async def test_browser_request_to_ready_seconds_times_creation_and_skips_reuse() -> None:
    manager = RealBrowserManager()
    creation_seconds = 0.05

    async def slow_create(*args: object, **kwargs: object) -> tuple[MagicMock, BrowserArtifacts, None]:
        await asyncio.sleep(creation_seconds)
        return MagicMock(), BrowserArtifacts(), None

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=slow_create)
        ),
        patch_browser_manager_app() as mock_app,
        capture_logs() as logs,
    ):
        configure_browser_context_acquired_hook(mock_app)
        state = await manager._create_browser_state(workflow_run_id="workflow-owner")
        manager.pages["child-workflow"] = state
        await manager.get_or_create_for_task(make_task("child-task", workflow_run_id="child-workflow"))
    events = {
        entry["workflow_run_id"]: entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"
    }
    assert events["workflow-owner"]["acquire_mode"] == "create"
    assert creation_seconds <= events["workflow-owner"]["browser_request_to_ready_seconds"] < 60
    assert events["child-workflow"]["acquire_mode"] == "reuse"
    assert "browser_request_to_ready_seconds" not in events["child-workflow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("owner", ["passive", "workflow", "explicit", "ambient"])
async def test_workflow_session_runtime_attribution_requires_acquisition(cached: bool, owner: str) -> None:
    manager = RealBrowserManager()
    context = MagicMock()
    context._impl_obj._closed = False
    context._impl_obj._close_was_called = False
    context._impl_obj._connection._closed_error = None
    state = RealBrowserState(pw=MagicMock(), browser_context=context)
    original = BrowserRuntimeLogContext(workflow_run_id="prior-owner", browser_session_id="session-owner")
    state.bind_runtime_event_context(original)
    state.record_browser_acquisition("attach")
    if cached:
        manager.pages["workflow-reader"] = state
    with (
        skyvern_context.scoped(
            SkyvernContext(
                workflow_run_id="workflow-reader",
                workflow_run_is_synthetic=owner != "workflow",
                browser_session_runnable_id="session-runnable" if owner == "ambient" else None,
            )
        ),
        patch_browser_manager_app() as mock_app,
        patch.object(real_browser_manager, "_rebind_pbs_download_dir", AsyncMock()),
        patch.object(manager, "_start_frame_publisher", AsyncMock()),
        patch.object(state, "get_working_page", AsyncMock(return_value=MagicMock())),
        patch.object(state, "get_or_create_page", AsyncMock()),
        capture_logs() as logs,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=state)
        result = await manager.get_or_create_for_workflow_run(
            make_workflow_run("workflow-reader"),
            browser_session_id="session-owner",
            browser_session_runnable_id="session-runnable" if owner == "explicit" else None,
        )
        assert result is state
        if not cached:
            assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_args.kwargs["acquire"] is (
                owner != "passive"
            )
        state._on_browser_context_closed(context)
        if manager._session_activity_renewer is not None:
            manager._session_activity_renewer.cancel()
            await asyncio.gather(manager._session_activity_renewer, return_exceptions=True)

    acquired = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert [entry["workflow_run_id"] for entry in acquired] == ([] if owner == "passive" else ["workflow-reader"])
    ended = [entry for entry in logs if entry.get("browser_runtime_event") == "runtime_ended"]
    assert len(ended) == 1
    assert ended[0]["workflow_run_id"] == ("prior-owner" if owner == "passive" else "workflow-reader")
    assert ended[0]["browser_session_id"] == "session-owner"
    if owner == "passive":
        assert state._runtime_event_context == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after_cleanup", ["session_released", "session_reacquired", "live_parent_keeps_browser", "terminal_close_hangs"]
)
async def test_runtime_end_run_phase_follows_the_runs_hold_on_the_browser(
    monkeypatch: pytest.MonkeyPatch, after_cleanup: str
) -> None:
    # A loss observed once the run has given its browser up (a released persistent session, or a teardown whose
    # context close overran its budget) must not read as a mid-run loss; a later acquirer or live sharer holds it.
    owner = f"wr_owner_{after_cleanup}"
    manager = RealBrowserManager()
    context = MagicMock(pages=[])
    context._impl_obj = SimpleNamespace(_closed=False, _close_was_called=False, _connection=None)
    context.browser.is_connected.return_value = True
    context._skyvern_cdp_download_interceptor = None
    context.cookies = AsyncMock(return_value=[])
    state = RealBrowserState(pw=MagicMock(stop=AsyncMock()), browser_context=context)
    state.bind_runtime_event_context(BrowserRuntimeLogContext(workflow_run_id=owner, browser_session_id="pbs_owner"))
    manager.pages[owner] = state

    with capture_logs() as logs:
        if after_cleanup == "live_parent_keeps_browser":
            manager.pages["wr_parent"] = state
            with _live_workflow_run_contexts(owner, "wr_parent"):
                await manager.cleanup_for_workflow_run(owner, [], close_browser_on_completion=True)
        elif after_cleanup == "terminal_close_hangs":

            async def hang_after_close_call() -> None:
                context._impl_obj._closing_or_closed = True
                await asyncio.Event().wait()

            context.close = hang_after_close_call
            monkeypatch.setattr(real_browser_state_module, "BROWSER_CLOSE_TIMEOUT", 0)
            monkeypatch.setattr(real_browser_state_module, "BROWSER_CONTEXT_CLOSE_TIMEOUT", 0)
            await manager.cleanup_for_workflow_run(owner, [], close_browser_on_completion=True)
            await asyncio.gather(*list(state._detached_teardown_tasks), return_exceptions=True)
        else:
            manager._persistent_session_leases[owner] = _PersistentSessionLease(
                session_id="pbs_owner", organization_id="org_test", runnable_id=owner, browser_state=state
            )
            sessions = MagicMock(release_browser_session=AsyncMock(return_value=True))
            monkeypatch.setattr(real_browser_manager, "app", MagicMock(PERSISTENT_SESSIONS_MANAGER=sessions))
            await manager.cleanup_for_workflow_run(
                owner,
                [],
                close_browser_on_completion=False,
                browser_session_id="pbs_owner",
                organization_id="org_test",
            )
            sessions.release_browser_session.assert_awaited_once()
            if after_cleanup == "session_reacquired":
                state.bind_runtime_event_context(
                    BrowserRuntimeLogContext.for_run(workflow_run_id="wr_next", browser_session_id="pbs_owner")
                )
        context._impl_obj._closed = True
        assert state.is_connected() is False

    ended = [entry for entry in logs if entry.get("browser_runtime_event") == "runtime_ended"]
    assert len(ended) == 1
    assert ended[0]["expected"] is False
    assert ended[0]["observation_source"] == "liveness_probe"
    assert ended[0]["workflow_run_id"] == ("wr_next" if after_cleanup == "session_reacquired" else owner)
    released = after_cleanup in {"session_released", "terminal_close_hangs"}
    assert ended[0]["run_phase"] == ("after_release" if released else "active")


@pytest.mark.asyncio
async def test_task_first_creation_gives_engine_flag_the_pinned_workflow_id() -> None:
    """A workflow-owned task that creates the browser first pins under workflow_run_id but keeps it
    out of browser-context creation (download-dir scoping). The engine-flag context must still carry
    that workflow_run_id — so both the flag distinct_id and its workflow_run_id property match the
    pinned run — while the browser context keeps the raw (None) workflow_run_id."""
    manager = RealBrowserManager()
    seen: dict[str, object] = {}

    async def capture(*, run_key: str | None, context: object) -> object:
        seen["run_key"] = run_key
        seen["context"] = context
        raise _StopBeforeBrowserContext

    with patch.object(manager, "get_or_resolve_engine_selection", side_effect=capture):
        with pytest.raises(_StopBeforeBrowserContext):
            await manager._create_browser_state(
                task_id="tsk_1",
                workflow_run_id=None,  # kept out of browser-context creation (download-dir scoping)
                engine_run_key="wr_1",
                engine_workflow_run_id="wr_1",
            )

    assert seen["run_key"] == "wr_1"
    assert seen["context"].workflow_run_id == "wr_1"  # engine flag sees the pinned workflow run
    assert seen["context"].task_id == "tsk_1"


@pytest.mark.asyncio
async def test_pbs_workflow_run_cache_hit_on_second_call() -> None:
    """PBS runs must hit the cache on subsequent calls and NOT re-enter the PBS branch."""
    manager = RealBrowserManager()
    cached_state = MagicMock()
    manager.pages["wfr_child"] = cached_state

    workflow_run = make_workflow_run("wfr_child")
    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="bs_123",
        )
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.assert_not_called()

    assert result is cached_state


@pytest.mark.asyncio
async def test_pbs_workflow_run_does_not_inherit_parent_browser() -> None:
    """Child PBS runs must NOT inherit the parent's browser on the first call."""
    manager = RealBrowserManager()
    parent_state = MagicMock()
    manager.pages["wfr_parent"] = parent_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")

    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="bs_123",
        )

    # Must use the PBS session, not the parent's browser
    assert result is pbs_state
    assert result is not parent_state


@pytest.mark.asyncio
async def test_pbs_workflow_run_returns_own_cache_not_parent() -> None:
    """When both child and parent are cached, PBS must return the child's own entry."""
    manager = RealBrowserManager()
    child_state = MagicMock()
    manager.pages["wfr_child"] = child_state
    manager.pages["wfr_parent"] = MagicMock()

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
    result = await manager.get_or_create_for_workflow_run(
        workflow_run=workflow_run,
        url="https://example.com",
        browser_session_id="bs_123",
    )

    assert result is child_state


@pytest.mark.asyncio
async def test_pbs_workflow_run_with_synthetic_run_does_not_assert_session_ownership() -> None:
    """SKY-13518: a synthetic bookkeeping run (minted per-action by run_sdk_action) never begins the
    session, so presenting it as the expected owner can only ever fail the DB ownership guard."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_synthetic")

    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    skyvern_context.set(SkyvernContext(workflow_run_id="wfr_synthetic", workflow_run_is_synthetic=True))
    try:
        with (
            patch_browser_manager_app() as mock_app,
            patch(
                "skyvern.webeye.real_browser_manager._rebind_pbs_download_dir",
                new_callable=AsyncMock,
            ) as mock_rebind,
        ):
            configure_browser_context_acquired_hook(mock_app)
            mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
            mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="bs_123",
            )
    finally:
        skyvern_context.reset()

    call_kwargs = mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_args.kwargs
    assert call_kwargs["expected_runnable_id"] is None
    # A synthetic run only reads a session owned by another runnable. It must not change that
    # runnable's download destination or acquire a lease that could later release the session.
    mock_rebind.assert_not_awaited()
    assert "wfr_synthetic" not in manager._persistent_session_leases


@pytest.mark.asyncio
async def test_pbs_workflow_run_without_lease_still_asserts_run_as_expected_owner() -> None:
    """Without the synthetic marker the run-id fallback stays: cross-process reads must keep being
    governed by the DB ownership guard (SKY-13473)."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_child")

    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="bs_123",
        )

    call_kwargs = mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_args.kwargs
    assert call_kwargs["expected_runnable_id"] == "wfr_child"


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_survives_the_goto", [True, False])
async def test_pbs_registry_after_a_failed_first_goto_holds_only_a_usable_browser(
    browser_survives_the_goto: bool,
) -> None:
    """SKY-18860: later blocks of the run find their browser through the registry. A goto that fails
    on the site or the proxy leaves the session's browser alive, so it must stay registered —
    otherwise every later block reports a missing browser instead of the navigation failure. A goto
    that fails because the cached CDP dropped leaves nothing usable, so the evicted state must go."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_child")

    error_message = (
        "Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED"
        if browser_survives_the_goto
        else "Connection closed while reading from the driver"
    )
    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=MagicMock())
    pbs_state.navigate_to_url = AsyncMock(
        side_effect=FailedToNavigateToUrl(url="https://example.com", error_message=error_message)
    )

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        # The reconnect after an evict finds the session gone, so the run keeps no browser at all.
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[pbs_state, None])
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.supports_evict_and_reconnect = MagicMock(return_value=True)

        with pytest.raises(FailedToNavigateToUrl):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="bs_123",
            )

    expected = pbs_state if browser_survives_the_goto else None
    assert manager.get_for_workflow_run(workflow_run_id="wfr_child") is expected


@pytest.mark.asyncio
async def test_non_pbs_workflow_run_cache_hit_on_second_call() -> None:
    """Non-PBS runs must also hit the early cache check on subsequent calls."""
    manager = RealBrowserManager()
    cached_state = MagicMock()
    manager.pages["wfr_child"] = cached_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
    result = await manager.get_or_create_for_workflow_run(
        workflow_run=workflow_run,
        url=None,
        browser_session_id=None,
    )

    assert result is cached_state


@pytest.mark.asyncio
async def test_non_pbs_workflow_run_inherits_parent_browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Non-PBS child runs must still inherit a healthy parent browser when no browser_session_id.

    Catches a stored console log in which only the storing run's saved values are replaced, or one stays in a URL, or
    what is left of a credential around one."""
    contexts = WorkflowContextManager()
    monkeypatch.setattr(forge_app, "WORKFLOW_CONTEXT_MANAGER", contexts)
    for run_id, password in (("wfr_parent", "door parent 4417"), ("wfr_child", "Kx7!@b1")):
        context = await contexts.initialize_workflow_run_context(
            MagicMock(), run_id, "Test", "w_1", "wpid_1", [], [], [], []
        )
        context.secrets["placeholder_ab12_password"] = password
    console_log = tmp_path / "console.log"
    console_log.write_text(
        "session_door parent 4417 sent\nKx7!@b1, boxKx7!@b1s, ?q=%20Kx7!%40b1\n"
        "password=Kx7!@b1!FooBar1\npassword=Zz%20Kx7!@b1!FooBar1\npassword=Zz9!door parent 4417!FooBar1\n"
    )
    manager = RealBrowserManager()
    parent_state = MagicMock(browser_artifacts=BrowserArtifacts(browser_console_log_path=str(console_log)))
    parent_state.get_working_page = AsyncMock(return_value=MagicMock())
    manager.pages["wfr_parent"] = parent_state

    assert manager.get_for_workflow_run("wfr_parent") is parent_state
    unshared_log = await manager.get_browser_console_log(parent_state, workflow_run_id="wfr_parent")
    result = await manager.get_or_create_for_workflow_run(
        workflow_run=make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent"),
        url=None,
        browser_session_id=None,
    )
    child_log = await manager.get_browser_console_log(parent_state, workflow_run_id="wfr_child")
    contexts.remove_workflow_run_context("wfr_child")
    parent_log = await manager.get_browser_console_log(parent_state, workflow_run_id="wfr_parent")

    assert result is parent_state
    # Both entries should be synced
    assert manager.pages["wfr_child"] is parent_state
    assert manager.pages["wfr_parent"] is parent_state
    assert unshared_log == console_log.read_bytes()
    assert child_log == parent_log
    assert parent_log.decode() == (
        "session_[REDACTED_SECRET] sent\n[REDACTED_SECRET], boxKx7!@b1s, ?q=%20[REDACTED_SECRET]\n"
        "password=[REDACTED_SECRET]\npassword=[REDACTED_SECRET]\npassword=[REDACTED_SECRET]\n"
    )


@pytest.mark.asyncio
async def test_child_run_does_not_adopt_stale_sibling_browser_without_page() -> None:
    """A parent_workflow_run_id entry is shared by every child run of the same parent.

    When independent child runs are dispatched to one long-lived worker (e.g. a
    sequential fan-out), a later child can find an earlier, already-completed
    sibling's torn-down browser under the parent key. It must NOT be adopted:
    its page is gone, so the first browser block would raise
    ``MissingBrowserStatePage`` ("Browser state page is missing"). The manager
    must instead evict the stale entry and create a fresh browser for the run.
    """
    manager = RealBrowserManager()
    # Sibling C1 completed and left a torn-down browser under the shared parent key.
    stale_state = MagicMock()
    stale_state.get_working_page = AsyncMock(return_value=None)
    stale_state.is_connected = MagicMock(return_value=False)
    manager.pages["wfr_parent"] = stale_state

    workflow_run = make_workflow_run("wfr_child_2", parent_workflow_run_id="wfr_parent")

    fresh_state = MagicMock()
    fresh_state.get_or_create_page = AsyncMock()

    with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as mock_create:
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id=None,
        )

    # A brand-new browser must be created, not the stale sibling state.
    mock_create.assert_awaited_once()
    assert result is fresh_state
    assert result is not stale_state
    # The fresh browser gets a page (the parent early-return path skips this).
    fresh_state.get_or_create_page.assert_awaited_once()
    # The stale entry must be replaced by the fresh browser, not left dangling.
    assert manager.pages["wfr_child_2"] is fresh_state
    assert manager.pages["wfr_parent"] is fresh_state


@pytest.mark.asyncio
async def test_child_run_recovers_live_inherited_browser_without_page() -> None:
    """A ``use_parent_browser_session`` child inherits the parent's in-memory browser via the
    shared parent key. When that browser is still live but its last valid tab was closed,
    ``get_working_page()`` returns ``None`` even though the context is connected. The manager
    must recreate a page in the SAME context (preserving the parent's cookies/session) instead
    of evicting the live browser and starting a fresh one — which would orphan the parent's
    browser and lose its session.
    """
    manager = RealBrowserManager()
    # Parent's live in-memory browser, currently tab-less (last page was closed).
    live_state = MagicMock()
    live_state.get_working_page = AsyncMock(side_effect=[None, MagicMock()])
    live_state.is_connected = MagicMock(return_value=True)
    # A genuinely live tab-less context answers the bounded read-only liveness probe.
    live_state.browser_context = MagicMock()
    live_state.browser_context.cookies = AsyncMock(return_value=[])
    live_state.get_or_create_page = AsyncMock()
    manager.pages["wfr_parent"] = live_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")

    with patch.object(manager, "_create_browser_state", new=AsyncMock()) as mock_create:
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id=None,
        )

    # The live inherited browser is adopted, not evicted.
    assert result is live_state
    mock_create.assert_not_awaited()
    # A page is recreated in the existing context so the parent's session is preserved.
    live_state.get_or_create_page.assert_awaited_once()
    # Both entries still point at the live browser so it stays tracked for cleanup.
    assert manager.pages["wfr_child"] is live_state
    assert manager.pages["wfr_parent"] is live_state


class _FakeDriverClosedError(Exception):
    """Production-shaped closed-transport error: a dead Playwright/Patchright driver pipe
    surfaces this message on the first round-trip after the connection silently died."""


class TargetClosedError(Exception):
    """Named to match Playwright/Patchright ``TargetClosedError`` by type name only.

    ``scripts/patch_browser.sh`` rewrites playwright -> patchright for the agent image but not
    for ``cloud/persistent_browsers``, so closed-transport classification must match by type
    name/message, never by imported class identity.
    """


@pytest.mark.asyncio
async def test_child_run_does_not_adopt_inherited_browser_with_dead_transport() -> None:
    """SKY-13389: ``is_connected()`` only reads cached client-side flags, so an inherited browser
    whose driver/CDP transport died while idle (a long sequential-gate wait, a reaped remote
    browser, a TCP half-close) still reports connected. Taking the #14311 same-context recovery
    then runs ``new_page()`` on a dead transport and crashes the run with
    "Connection closed while reading from the driver". The manager must actively probe the
    transport before same-context recovery and, on a dead transport, evict + create a fresh
    browser instead.
    """
    manager = RealBrowserManager()
    # Inherited parent-key browser: page-less, reports connected (cached false positive),
    # but every real round-trip over its dead driver raises the closed-transport error.
    dead_state = MagicMock()
    dead_state.get_working_page = AsyncMock(return_value=None)
    dead_state.is_connected = MagicMock(return_value=True)
    dead_state.browser_context = MagicMock()
    dead_state.browser_context.cookies = AsyncMock(
        side_effect=_FakeDriverClosedError("BrowserContext.cookies: Connection closed while reading from the driver")
    )
    # If the pre-fix #14311 path is taken, new_page() inside get_or_create_page raises the same
    # error and crashes the run (reproducing the production crash signature).
    dead_state.get_or_create_page = AsyncMock(
        side_effect=_FakeDriverClosedError("BrowserContext.new_page: Connection closed while reading from the driver")
    )
    manager.pages["wfr_parent"] = dead_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
    fresh_state = MagicMock()
    fresh_state.get_or_create_page = AsyncMock()

    with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as mock_create:
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id=None,
        )

    # A fresh browser is created; the dead browser is never recovered in-place.
    mock_create.assert_awaited_once()
    assert result is fresh_state
    assert result is not dead_state
    dead_state.get_or_create_page.assert_not_awaited()
    assert manager.pages["wfr_child"] is fresh_state
    assert manager.pages["wfr_parent"] is fresh_state


@pytest.mark.asyncio
async def test_child_run_evicts_inherited_browser_when_transport_probe_times_out() -> None:
    """A dead transport can hang rather than error; the bounded probe must time out and classify
    the inherited browser disconnected so the run gets a fresh browser instead of stalling."""
    manager = RealBrowserManager()
    dead_state = MagicMock()
    dead_state.get_working_page = AsyncMock(return_value=None)
    dead_state.is_connected = MagicMock(return_value=True)

    async def _hang(*args: object, **kwargs: object) -> list:
        await asyncio.sleep(1)
        return []

    dead_state.browser_context = MagicMock()
    dead_state.browser_context.cookies = _hang
    dead_state.get_or_create_page = AsyncMock()
    manager.pages["wfr_parent"] = dead_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
    fresh_state = MagicMock()
    fresh_state.get_or_create_page = AsyncMock()

    with (
        patch.object(real_browser_manager, "_INHERITED_BROWSER_LIVENESS_PROBE_TIMEOUT_SECONDS", 0.01),
        patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as mock_create,
    ):
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id=None,
        )

    mock_create.assert_awaited_once()
    assert result is fresh_state
    dead_state.get_or_create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_run_evicts_inherited_browser_on_target_closed_by_name() -> None:
    """Closed-transport is classified by exception type NAME, not imported identity, because
    scripts/patch_browser.sh swaps playwright -> patchright for the agent image only. A
    TargetClosedError from either package (message alone not matching) still evicts + goes fresh."""
    manager = RealBrowserManager()
    dead_state = MagicMock()
    dead_state.get_working_page = AsyncMock(return_value=None)
    dead_state.is_connected = MagicMock(return_value=True)
    dead_state.browser_context = MagicMock()
    dead_state.browser_context.cookies = AsyncMock(side_effect=TargetClosedError("boom"))
    dead_state.get_or_create_page = AsyncMock()
    manager.pages["wfr_parent"] = dead_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
    fresh_state = MagicMock()
    fresh_state.get_or_create_page = AsyncMock()

    with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as mock_create:
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id=None,
        )

    mock_create.assert_awaited_once()
    assert result is fresh_state
    dead_state.get_or_create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_run_reraises_unexpected_probe_error() -> None:
    """An unexpected (non closed-transport) probe error must propagate, never be silently
    converted into a fresh-browser fallback that could mask a real defect."""
    manager = RealBrowserManager()
    state = MagicMock()
    state.get_working_page = AsyncMock(return_value=None)
    state.is_connected = MagicMock(return_value=True)
    state.browser_context = MagicMock()
    state.browser_context.cookies = AsyncMock(side_effect=ValueError("unexpected probe failure"))
    manager.pages["wfr_parent"] = state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")

    with patch.object(manager, "_create_browser_state", new=AsyncMock()) as mock_create:
        with pytest.raises(ValueError, match="unexpected probe failure"):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id=None,
            )

    mock_create.assert_not_awaited()


@pytest.mark.asyncio
async def test_inherited_browser_transport_alive_skips_probe_when_already_disconnected() -> None:
    state = MagicMock()
    state.is_connected = MagicMock(return_value=False)
    state.browser_context = MagicMock()
    state.browser_context.cookies = AsyncMock()

    assert await real_browser_manager._inherited_browser_transport_alive(state) is False
    state.browser_context.cookies.assert_not_awaited()


@pytest.mark.asyncio
async def test_inherited_browser_transport_alive_false_when_no_context() -> None:
    state = MagicMock()
    state.is_connected = MagicMock(return_value=True)
    state.browser_context = None

    assert await real_browser_manager._inherited_browser_transport_alive(state) is False


@pytest.mark.asyncio
async def test_inherited_browser_transport_alive_true_when_probe_succeeds() -> None:
    state = MagicMock()
    state.is_connected = MagicMock(return_value=True)
    state.browser_context = MagicMock()
    state.browser_context.cookies = AsyncMock(return_value=[])

    assert await real_browser_manager._inherited_browser_transport_alive(state) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["closed", "timeout", "cancelled", "error", "replaced"])
async def test_runtime_disconnect_inherited_probe_is_observational(outcome: str) -> None:
    context = MagicMock(pages=[])
    context._impl_obj = SimpleNamespace(_closed=False, _close_was_called=False, _connection=None)
    context.browser.is_connected.return_value = True
    state = RealBrowserState(pw=MagicMock(), browser_context=context)
    error = {
        "closed": TargetClosedError("private error detail"),
        "timeout": TimeoutError(),
        "cancelled": asyncio.CancelledError("cancelled probe"),
        "error": ValueError("unexpected probe"),
        "replaced": TargetClosedError("stale probe"),
    }[outcome]

    async def probe() -> None:
        if outcome == "replaced":
            state.browser_context = MagicMock(pages=[])
        raise error

    context.cookies = probe
    with capture_logs() as logs:
        if outcome in {"cancelled", "error"}:
            with pytest.raises(type(error)) as raised:
                await real_browser_manager._inherited_browser_transport_alive(state)
            assert raised.value is error
        else:
            assert await real_browser_manager._inherited_browser_transport_alive(state) is False
        if outcome in {"closed", "timeout"}:
            state._on_browser_context_closed(context)
    events = [entry for entry in logs if entry.get("browser_runtime_event") == "runtime_ended"]
    if outcome in {"closed", "timeout"}:
        assert len(events) == 1
        assert events[0]["disconnect_kind"] == "connection_unusable"
        assert events[0]["disconnect_evidence"] == (
            "round_trip_timeout" if outcome == "timeout" else "round_trip_failure"
        )
        assert events[0]["observation_source"] == "liveness_probe"
        assert "private error detail" not in str(events[0])
    else:
        assert events == []


def make_task(
    task_id: str,
    organization_id: str = "org_test",
    proxy_location: object = None,
    workflow_run_id: str | None = None,
) -> MagicMock:
    task = MagicMock()
    task.task_id = task_id
    task.organization_id = organization_id
    task.proxy_location = proxy_location
    task.workflow_run_id = workflow_run_id
    task.requested_by = None
    task.url = "https://example.com"
    task.workflow_permanent_id = None
    task.extra_http_headers = None
    task.browser_address = None
    return task


def make_session(
    proxy_location: ProxyLocationInput | str | None = None,
    proxy_session_id: str | None = None,
    profile_read_only: bool = False,
) -> MagicMock:
    session = MagicMock()
    session.proxy_location = proxy_location
    session.proxy_session_id = proxy_session_id
    session.browser_settings = None
    session.profile_read_only = profile_read_only
    return session


def _merge_cloud_proxy_session_headers(
    extra_http_headers: dict[str, str] | None,
    proxy_session_id: str,
) -> dict[str, str]:
    headers = dict(extra_http_headers or {})
    headers.setdefault("dedicated-ip", proxy_session_id)
    return headers


@pytest.mark.asyncio
async def test_task_browser_inherits_session_proxy_and_timezone_when_no_browser_state() -> None:
    """When a task has a browser_session_id and no in-memory browser state, the session's launch settings are used."""
    manager = RealBrowserManager()
    task = make_task("tsk_1", proxy_location="RESIDENTIAL")
    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session_proxy = "RESIDENTIAL_DE"
    session = make_session(proxy_location=session_proxy)
    session.browser_settings = BrowserSettings(timezone_id="Africa/Kampala")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.AGENT_FUNCTION.merge_proxy_session_extra_http_headers.side_effect = _merge_cloud_proxy_session_headers
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_task(task=task, browser_session_id="pbs_123")

        mock_create.assert_awaited_once()
        _, kwargs = mock_create.call_args
        assert kwargs["proxy_location"] == session_proxy
        assert kwargs["timezone_id"] == "Africa/Kampala"


@pytest.mark.asyncio
async def test_a_workflow_task_on_an_attached_session_records_the_run_receipt_as_unapplied() -> None:
    manager = RealBrowserManager()
    task = make_task("tsk_tz", workflow_run_id="wr_tz")
    run = make_workflow_run("wr_tz")
    run.browser_settings = BrowserSettings(timezone_id="Africa/Kampala")
    run.reuse_bound_key = None
    attached_session = make_session()
    attached_session.created_for_workflow_run_id = None
    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()
    new_browser_state.get_working_page = AsyncMock(return_value=_page_reporting("America/New_York", "Africa/Kampala"))

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=attached_session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()
        mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(return_value=run)
        record = mock_app.DATABASE.workflow_runs.record_workflow_run_browser_settings_receipt = AsyncMock()
        with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)):
            await manager.get_or_create_for_task(task=task, browser_session_id="pbs_attached")

    assert record.await_args.args == (
        "wr_tz",
        "org_test",
        build_timezone_receipt("Africa/Kampala", "America/New_York", BrowserSettingsSource.existing_session),
    )


@pytest.mark.asyncio
async def test_task_does_not_cache_a_browser_rejected_by_terminal_session() -> None:
    manager = RealBrowserManager()
    task = make_task("tsk_rejected")
    candidate = MagicMock()
    candidate.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock(
            side_effect=BrowserStatePublicationRejected("pbs_rejected")
        )
        with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=candidate)):
            with pytest.raises(BrowserStatePublicationRejected):
                await manager.get_or_create_for_task(task=task, browser_session_id="pbs_rejected")

    assert task.task_id not in manager.pages
    candidate.get_or_create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_browser_inherits_session_proxy_pin_when_no_browser_state() -> None:
    manager = RealBrowserManager()
    task = make_task("tsk_1", proxy_location="RESIDENTIAL", workflow_run_id="wr_1")
    task.extra_http_headers = {"X-Test": "1"}
    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session = make_session(proxy_location="RESIDENTIAL_ISP", proxy_session_id="abc1234567")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.AGENT_FUNCTION.merge_proxy_session_extra_http_headers.side_effect = _merge_cloud_proxy_session_headers
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_task(task=task, browser_session_id="pbs_123")

    expected_headers = {"X-Test": "1", "dedicated-ip": "abc1234567"}
    assert mock_create.await_args.kwargs["extra_http_headers"] == expected_headers
    assert new_browser_state.get_or_create_page.await_args.kwargs["extra_http_headers"] == expected_headers
    assert new_browser_state.get_or_create_page.await_args.kwargs["browser_session_id"] == "pbs_123"
    assert new_browser_state.get_or_create_page.await_args.kwargs["navigation_run_id"] == "wr_1"
    assert "workflow_run_id" not in new_browser_state.get_or_create_page.await_args.kwargs
    assert task.extra_http_headers == {"X-Test": "1"}


@pytest.mark.asyncio
async def test_task_browser_uses_task_proxy_when_session_has_no_proxy() -> None:
    """When the session has no proxy_location, the task's proxy_location is used."""
    manager = RealBrowserManager()
    task_proxy = "RESIDENTIAL_US"
    task = make_task("tsk_2", proxy_location=task_proxy)
    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session = make_session(proxy_location=None)

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_task(task=task, browser_session_id="pbs_123")

        mock_create.assert_awaited_once()
        _, kwargs = mock_create.call_args
        assert kwargs["proxy_location"] == task_proxy


@pytest.mark.asyncio
async def test_workflow_run_browser_inherits_session_proxy_when_no_browser_state() -> None:
    """When a workflow run has a browser_session_id and no in-memory state, the session's proxy is used."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_1")
    workflow_run.proxy_location = "RESIDENTIAL"

    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session_proxy = "RESIDENTIAL_FR"
    session = make_session(proxy_location=session_proxy)

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_456",
            )

        mock_create.assert_awaited_once()
        _, kwargs = mock_create.call_args
        assert kwargs["proxy_location"] == session_proxy


@pytest.mark.asyncio
async def test_workflow_does_not_cache_a_browser_rejected_by_terminal_session() -> None:
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_rejected")
    candidate = MagicMock()
    candidate.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock(
            side_effect=BrowserStatePublicationRejected("pbs_rejected")
        )
        with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=candidate)):
            with pytest.raises(BrowserStatePublicationRejected):
                await manager.get_or_create_for_workflow_run(
                    workflow_run=workflow_run,
                    url="https://example.com",
                    browser_session_id="pbs_rejected",
                )

    assert workflow_run.workflow_run_id not in manager.pages
    candidate.get_or_create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_run_browser_inherits_session_proxy_pin_when_no_browser_state() -> None:
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_1")
    workflow_run.extra_http_headers = {"X-Test": "1"}

    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session = make_session(proxy_location="RESIDENTIAL_ISP", proxy_session_id="abc1234567")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.AGENT_FUNCTION.merge_proxy_session_extra_http_headers.side_effect = _merge_cloud_proxy_session_headers
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_456",
            )

    expected_headers = {"X-Test": "1", "dedicated-ip": "abc1234567"}
    assert mock_create.await_args.kwargs["extra_http_headers"] == expected_headers
    assert new_browser_state.get_or_create_page.await_args.kwargs["extra_http_headers"] == expected_headers
    assert new_browser_state.get_or_create_page.await_args.kwargs["browser_session_id"] == "pbs_456"
    assert workflow_run.extra_http_headers == {"X-Test": "1"}


@pytest.mark.asyncio
async def test_workflow_run_browser_opens_read_only_profile_of_read_only_session() -> None:
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_read_only")
    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=make_session(profile_read_only=True))
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_456",
                browser_profile_id="bp_user",
            )

    assert mock_create.await_args.kwargs["profile_read_only"] is True
    assert mock_create.await_args.kwargs["browser_profile_id"] == "bp_user"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_for_workflow_run_id", "profile_read_only", "browser_profile_loaded", "session_profile_id", "tagged"),
    [
        pytest.param("wfr_attach", True, True, "bp_user", True, id="run-owned-read-only-session"),
        pytest.param("wfr_attach", False, True, "bp_user", False, id="writable-session"),
        pytest.param(None, True, True, "bp_user", False, id="session-not-created-for-run"),
        pytest.param("wfr_attach", True, False, "bp_user", False, id="profile-not-loaded"),
        pytest.param("wfr_attach", True, True, "bp_other", False, id="session-holds-other-profile"),
    ],
)
async def test_sign_in_failure_on_attached_session_is_signed_out_only_for_its_run_owned_profile(
    monkeypatch: pytest.MonkeyPatch,
    created_for_workflow_run_id: str | None,
    profile_read_only: bool,
    browser_profile_loaded: bool,
    session_profile_id: str,
    tagged: bool,
) -> None:
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_attach", browser_profile_id="bp_user")
    workflow_run.browser_sink_profile_id = "bp_user"
    attached_state = MagicMock()
    attached_state.browser_artifacts = BrowserArtifacts(browser_session_dir="/tmp/attached-connect-dir")
    attached_state.get_working_page = AsyncMock(return_value=None)
    attached_state.get_or_create_page = AsyncMock()
    session = SimpleNamespace(
        created_for_workflow_run_id=created_for_workflow_run_id,
        profile_read_only=profile_read_only,
        browser_profile_loaded=browser_profile_loaded,
        browser_profile_id=session_profile_id,
    )

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=attached_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run, url="https://example.com", browser_session_id="pbs_auto"
        )

    monkeypatch.setattr(forge_app.BROWSER_MANAGER, "get_for_workflow_run", manager.get_for_workflow_run)
    monkeypatch.setattr(
        workflow_service_module,
        "_SAVED_PROFILE_WITHOUT_CREDENTIAL",
        {"wfr_attach": workflow_service_module._SavedProfileWithoutCredential("bp_user", None, object())},
    )
    sign_in = {"category": "WRONG_PAGE_STATE", "confidence_float": 0.9, "reason_code": SIGN_IN_FORM_VISIBLE_REASON_CODE}

    categories = WorkflowService._with_saved_profile_signed_out("wfr_attach", WorkflowRunStatus.failed, [sign_in])

    assert categories is not None
    assert (categories[0]["reason_code"] == SAVED_PROFILE_SIGNED_OUT_REASON_CODE) is tagged

    store_browser_profile = AsyncMock()
    monkeypatch.setattr(workflow_service_module.app.STORAGE, "store_browser_profile", store_browser_profile)
    await WorkflowService()._persist_run_sink_profile_if_needed(
        workflow_run=workflow_run,
        browser_state=attached_state,
        close_browser_on_completion=True,
        effective_workflow_run_status=WorkflowRunStatus.completed,
    )
    store_browser_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_run_browser_uses_workflow_proxy_when_session_has_no_proxy() -> None:
    """When the session has no proxy_location, the workflow run's proxy_location is used."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_2")
    wf_proxy = "RESIDENTIAL_IE"
    workflow_run.proxy_location = wf_proxy

    new_browser_state = MagicMock()
    new_browser_state.get_or_create_page = AsyncMock()

    session = make_session(proxy_location=None)

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with patch.object(
            manager, "_create_browser_state", new=AsyncMock(return_value=new_browser_state)
        ) as mock_create:
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_456",
            )

        mock_create.assert_awaited_once()
        _, kwargs = mock_create.call_args
        assert kwargs["proxy_location"] == wf_proxy


def _make_browser_state_with_video(video_path: str) -> MagicMock:
    video_artifact = MagicMock()
    video_artifact.video_path = video_path
    video_artifact.video_data = None
    browser_state = MagicMock()
    browser_state.browser_artifacts.video_artifacts = [video_artifact]
    return browser_state


@pytest.mark.asyncio
async def test_get_video_artifacts_finalize_true_prepares_upload(tmp_path) -> None:
    """The default (finalize=True) path prepares finalized recording bytes and extension."""
    src = tmp_path / "recording.webm"
    src.write_bytes(b"raw-webm-bytes")
    prepared = tmp_path / "recording.mp4"
    prepared.write_bytes(b"compressed-mp4-bytes")
    browser_state = _make_browser_state_with_video(str(src))

    with patch(
        "skyvern.webeye.real_browser_manager.prepare_recording_for_upload",
        lambda path: fake_prepared_recording(path, str(prepared)),
    ):
        artifacts = await RealBrowserManager().get_video_artifacts(browser_state=browser_state)

    assert artifacts[0].video_data == b"compressed-mp4-bytes"
    assert artifacts[0].video_file_extension == "mp4"


@pytest.mark.asyncio
async def test_get_video_artifacts_finalize_false_skips_ffmpeg(tmp_path) -> None:
    """finalize=False is the per-step-snapshot path: read raw bytes, never spawn ffmpeg.

    This is what prevents long browser tasks from firing one ffmpeg subprocess per step
    (the step-sync runs while the recording file is still open — remux is pointless there).
    """
    src = tmp_path / "recording.webm"
    src.write_bytes(b"partial-webm-bytes")
    browser_state = _make_browser_state_with_video(str(src))

    with patch("skyvern.webeye.real_browser_manager.prepare_recording_for_upload") as m:
        artifacts = await RealBrowserManager().get_video_artifacts(browser_state=browser_state, finalize=False)

    m.assert_not_called()
    assert artifacts[0].video_data == b"partial-webm-bytes"
    assert artifacts[0].video_file_extension == "webm"


@pytest.mark.asyncio
async def test_get_video_artifacts_non_webm_skips_ffmpeg(tmp_path) -> None:
    """Non-WebM container files (e.g. fully-formed MP4 from a remote source)
    are container-valid already; the extension-based short-circuit reads them raw."""
    src = tmp_path / "recording.mp4"
    src.write_bytes(b"mp4-bytes")
    browser_state = _make_browser_state_with_video(str(src))

    with patch.object(real_browser_manager, "prepare_recording_for_upload", new=AsyncMock()) as m:
        artifacts = await RealBrowserManager().get_video_artifacts(browser_state=browser_state)

    m.assert_not_called()
    assert artifacts[0].video_data == b"mp4-bytes"


@pytest.mark.asyncio
async def test_get_video_artifacts_empty_snapshot_path_does_not_warn() -> None:
    """The finalize=False snapshot path runs once per step on browsers that never record
    locally (remote/CDP/persistent sessions), where an empty list is the expected state."""
    browser_state = MagicMock()
    browser_state.browser_artifacts.video_artifacts = []

    with patch.object(real_browser_manager, "LOG") as mock_log:
        artifacts = await RealBrowserManager().get_video_artifacts(browser_state=browser_state, finalize=False)

    assert artifacts == []
    mock_log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_get_video_artifacts_empty_finalize_path_warns() -> None:
    """At finalize time the browser is closing, so a missing recording is a real signal."""
    browser_state = MagicMock()
    browser_state.browser_artifacts.video_artifacts = []

    with patch.object(real_browser_manager, "LOG") as mock_log:
        artifacts = await RealBrowserManager().get_video_artifacts(browser_state=browser_state)

    assert artifacts == []
    mock_log.warning.assert_called_once()


def _make_page_mock(video_path: str | None) -> MagicMock:
    page = MagicMock()
    if video_path is None:
        page.video = None
    else:
        page.video = MagicMock()
        page.video.path = AsyncMock(return_value=video_path)
    return page


@pytest.mark.asyncio
async def test_popup_video_listener_picks_up_popup_page() -> None:
    """set_popup_video_listener registers popup video paths on the page event."""

    artifacts = BrowserArtifacts(video_artifacts=[VideoArtifact(video_path="/tmp/videos/main.webm")])
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    popup = _make_page_mock("/tmp/videos/popup.webm")
    await handler(popup)

    paths = [va.video_path for va in artifacts.video_artifacts]
    assert paths == ["/tmp/videos/main.webm", "/tmp/videos/popup.webm"]


@pytest.mark.asyncio
async def test_popup_video_listener_deduplicates() -> None:
    """Already-tracked pages are not added twice."""

    artifacts = BrowserArtifacts(video_artifacts=[VideoArtifact(video_path="/tmp/videos/main.webm")])
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    page = _make_page_mock("/tmp/videos/main.webm")
    await handler(page)

    assert len(artifacts.video_artifacts) == 1


@pytest.mark.asyncio
async def test_popup_video_listener_skips_pages_without_video() -> None:
    """Pages with no video (e.g. about:blank) are silently skipped."""

    artifacts = BrowserArtifacts()
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    await handler(_make_page_mock(None))

    assert len(artifacts.video_artifacts) == 0


@pytest.mark.asyncio
async def test_popup_video_listener_multiple_popups() -> None:
    """Multiple popup pages from loop iterations are all captured."""

    artifacts = BrowserArtifacts(video_artifacts=[VideoArtifact(video_path="/tmp/videos/main.webm")])
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    for name in ["popup1", "popup2", "popup3"]:
        await handler(_make_page_mock(f"/tmp/videos/{name}.webm"))

    paths = [va.video_path for va in artifacts.video_artifacts]
    assert paths == [
        "/tmp/videos/main.webm",
        "/tmp/videos/popup1.webm",
        "/tmp/videos/popup2.webm",
        "/tmp/videos/popup3.webm",
    ]


@pytest.mark.asyncio
async def test_popup_video_listener_skips_page_discarded_before_it_registers() -> None:
    """RealBrowserState.discard_page_video() may tombstone a page while
    set_popup_video_listener's fire-and-forget _on_page for that same page is still awaiting
    video.path() — the late registration must not re-append after the discard."""

    artifacts = BrowserArtifacts(video_artifacts=[VideoArtifact(video_path="/tmp/videos/main.webm")])
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    orphan = _make_page_mock("/tmp/videos/orphan.webm")

    # Simulate the discard landing first (RealBrowserState._close_all_other_pages tombstones
    # synchronously, before it ever awaits anything), then the listener's registration resolving.
    artifacts.discard_page_video(orphan)
    await handler(orphan)

    paths = [va.video_path for va in artifacts.video_artifacts]
    assert paths == ["/tmp/videos/main.webm"]


@pytest.mark.asyncio
async def test_set_working_page_does_not_touch_video_artifacts() -> None:
    """set_working_page only sets the working page; video tracking is handled by the listener."""

    artifacts = BrowserArtifacts()
    state = RealBrowserState(pw=MagicMock(), browser_context=MagicMock(), browser_artifacts=artifacts)

    page = _make_page_mock("/tmp/v/page.webm")
    await state.set_working_page(page, index=0)

    assert len(artifacts.video_artifacts) == 0


@pytest.mark.asyncio
async def test_popup_video_listener_registers_pre_existing_pages() -> None:
    """Pages that already exist when the listener is registered are captured."""
    import asyncio

    artifacts = BrowserArtifacts()
    initial_page = _make_page_mock("/tmp/videos/initial.webm")
    browser_context = MagicMock()
    browser_context.pages = [initial_page]
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    # Let the ensure_future tasks run to completion (registration spans multiple loop turns)
    async with asyncio.timeout(1):
        while not artifacts.video_artifacts:
            await asyncio.sleep(0)

    paths = [va.video_path for va in artifacts.video_artifacts]
    assert paths == ["/tmp/videos/initial.webm"]


@pytest.mark.asyncio
async def test_popup_video_listener_page_closed_no_warning() -> None:
    """PlaywrightError (e.g. Page closed) must not produce a WARNING log."""
    import structlog.testing
    from playwright.async_api import Error as PlaywrightError

    artifacts = BrowserArtifacts()
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    page = MagicMock()
    page.video = MagicMock()
    page.video.path = AsyncMock(side_effect=PlaywrightError("Page closed"))

    with structlog.testing.capture_logs() as cap:
        await handler(page)

    assert len(artifacts.video_artifacts) == 0
    warning_events = [e for e in cap if e["log_level"] == "warning"]
    assert len(warning_events) == 0


@pytest.mark.asyncio
async def test_popup_video_listener_timeout_logs_sanitized_origin() -> None:
    """TimeoutError logs WARNING with only the domain, no query params or PII."""
    import structlog.testing

    artifacts = BrowserArtifacts()
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    page = MagicMock()
    page.video = MagicMock()
    page.video.path = AsyncMock(side_effect=TimeoutError())
    page.url = "https://user:pass@example.com/o/oauth2/auth?client_id=secret&redirect_uri=https://evil.com"

    with structlog.testing.capture_logs() as cap:
        await handler(page)

    assert len(artifacts.video_artifacts) == 0
    warning_events = [e for e in cap if e["log_level"] == "warning"]
    assert len(warning_events) == 1
    logged = str(warning_events[0])
    assert "example.com" in logged  # nosemgrep: incomplete-url-substring-sanitization
    assert "user:pass" not in logged
    assert "client_id=secret" not in logged
    assert "redirect_uri" not in logged


@pytest.mark.asyncio
async def test_popup_video_listener_timeout_url_error_safe() -> None:
    """If page.url itself raises, the handler still completes without crashing."""
    artifacts = BrowserArtifacts()
    browser_context = MagicMock()
    set_popup_video_listener(browser_context=browser_context, browser_artifacts=artifacts)

    handler = browser_context.on.call_args[0][1]
    page = MagicMock()
    page.video = MagicMock()
    page.video.path = AsyncMock(side_effect=TimeoutError())
    type(page).url = property(lambda self: (_ for _ in ()).throw(RuntimeError("page destroyed")))

    await handler(page)
    assert len(artifacts.video_artifacts) == 0


@pytest.mark.parametrize(
    ("shared_with_parent", "expected_deferred_close", "expected_release_driver"),
    [(False, True, None), (True, False, False)],
)
@pytest.mark.asyncio
async def test_cleanup_persists_session_cookies_when_close_deferred_for_streams(
    monkeypatch: pytest.MonkeyPatch,
    shared_with_parent: bool,
    expected_deferred_close: bool,
    expected_release_driver: bool | None,
) -> None:
    """Active CDP streams defer the browser close, so cleanup must snapshot session cookies before
    store_browser_session archives the dir — the deferred close runs too late."""
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.browser_artifacts.browser_session_dir = "/tmp/fake_profile"
    browser_state.close = AsyncMock()
    manager.pages["wfr_streamed"] = browser_state
    manager.pages["tsk_streamed"] = browser_state
    if shared_with_parent:
        manager.pages["wr_parent"] = browser_state

    persist_mock = AsyncMock()
    defer_mock = MagicMock(return_value=True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.persist_session_cookies", persist_mock)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.set_deferred_close_params", defer_mock)

    # The parent alias only suppresses the close when it is a genuinely live run in this process.
    with _live_workflow_run_contexts("wr_parent"):
        result = await manager.cleanup_for_workflow_run(
            "wfr_streamed",
            task_ids=["tsk_streamed"],
            close_browser_on_completion=True,
        )

    persist_mock.assert_awaited_once_with(browser_state.browser_context, "/tmp/fake_profile")
    defer_mock.assert_called_once_with(
        "wfr_streamed",
        expected_deferred_close,
        release_driver=expected_release_driver,
        deferred_browser_state=browser_state,
        owner=None,
    )
    browser_state.close.assert_not_awaited()
    assert "tsk_streamed" not in manager.pages
    assert result.recording_finalized is False


@pytest.mark.parametrize("close_succeeded", [True, False])
@pytest.mark.asyncio
async def test_cleanup_closes_when_stream_disconnects_before_deferral(
    monkeypatch: pytest.MonkeyPatch,
    close_succeeded: bool,
) -> None:
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.browser_artifacts.browser_session_dir = "/tmp/fake_profile"
    browser_state.close = AsyncMock(return_value=close_succeeded)
    manager.pages["wfr_streamed"] = browser_state
    manager.pages["tsk_streamed"] = browser_state

    monkeypatch.setattr(
        "skyvern.webeye.real_browser_manager.persist_session_cookies",
        AsyncMock(),
    )
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: True)
    monkeypatch.setattr(
        "skyvern.webeye.real_browser_manager.set_deferred_close_params",
        lambda *args, **kwargs: False,
    )

    result = await manager.cleanup_for_workflow_run(
        "wfr_streamed",
        task_ids=["tsk_streamed"],
        close_browser_on_completion=True,
    )

    browser_state.close.assert_awaited_once_with(close_browser_on_completion=True, release_driver=None)
    assert "tsk_streamed" not in manager.pages
    assert result.recording_finalized is close_succeeded


@pytest.mark.asyncio
async def test_public_workflow_cleanup_defers_owner_release_until_final_stream_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_run_id = "wfr_owner_stream"
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.browser_artifacts.browser_session_dir = "/tmp/fake_profile"
    browser_state.close = AsyncMock(return_value=False)
    manager.pages[workflow_run_id] = browser_state
    manager._persistent_session_leases[workflow_run_id] = _PersistentSessionLease(
        session_id="pbs_owner_stream",
        organization_id="org_test",
        runnable_id=workflow_run_id,
        browser_state=browser_state,
    )
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(return_value=True)
    fake_app = MagicMock(BROWSER_MANAGER=manager, PERSISTENT_SESSIONS_MANAGER=sessions)

    import skyvern.forge as forge_module

    monkeypatch.setattr(forge_module, "app", fake_app)
    monkeypatch.setattr(real_browser_manager, "app", fake_app)
    monkeypatch.setattr(real_browser_manager, "persist_session_cookies", AsyncMock())
    assert registries.try_stream_ref_inc(workflow_run_id) is True

    await manager.cleanup_for_workflow_run(
        workflow_run_id,
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id="pbs_owner_stream",
        organization_id="org_test",
    )

    sessions.release_browser_session.assert_not_awaited()
    browser_state.close.assert_not_awaited()

    await registries.stream_ref_dec(workflow_run_id)

    browser_state.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=False)
    sessions.release_browser_session.assert_awaited_once_with(
        session_id="pbs_owner_stream",
        organization_id="org_test",
        expected_runnable_id=workflow_run_id,
        expected_runnable_generation_id=None,
        expected_browser_state=browser_state,
    )


@pytest.mark.asyncio
async def test_public_workflow_cleanup_installs_closing_tombstone_before_first_await(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_run_id = "wfr_cleanup_race"
    manager = RealBrowserManager()
    cleanup_awaited = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def blocked_drop(_: str) -> None:
        cleanup_awaited.set()
        await allow_cleanup.wait()

    monkeypatch.setattr(manager, "_drop_engine_owner", blocked_drop)
    cleanup = asyncio.create_task(manager.cleanup_for_workflow_run(workflow_run_id, task_ids=[]))
    await cleanup_awaited.wait()

    attached = registries.try_stream_ref_inc(workflow_run_id)
    allow_cleanup.set()
    await cleanup
    assert attached is False


@pytest.mark.asyncio
async def test_script_acquisition_reports_a_live_session_before_the_lease_exists() -> None:
    # begin_session publishes occupancy, but the lease only lands once the attach returns — and occupy
    # does not extend started_at/timeout_minutes. A reused session already past timeout+grace would
    # therefore sit occupied-but-unleased for the whole attach, and the reaper (which reads liveness
    # from this manager) would reap it out from under the run.
    manager = RealBrowserManager()
    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()
    during_attach: list[set[str]] = []

    async def _begin_session(**kwargs: object) -> str:
        during_attach.append(manager.live_session_runnable_ids())
        return "gen_attach"

    async def _get_browser_state(*args: object, **kwargs: object) -> MagicMock:
        during_attach.append(manager.live_session_runnable_ids())
        return pbs_state

    with (
        patch_browser_manager_app() as mock_app,
        skyvern_context.scoped(
            SkyvernContext(
                task_id="tsk_script_policy",
                workflow_run_id="wfr_script_policy",
                workflow_permanent_id="wpid_script_policy",
            )
        ),
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(side_effect=_begin_session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=_get_browser_state)

        await manager.get_or_create_for_script(
            script_id="s_attach",
            browser_session_id="pbs_attach",
            organization_id="org_test",
        )

    assert during_attach == [{"s_attach"}, {"s_attach"}]
    # The lease takes over with no gap once the attach completes.
    assert manager._persistent_session_leases["s_attach"].runnable_id == "s_attach"
    assert manager.live_session_runnable_ids() == {"s_attach"}
    assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_args.kwargs == {
        "organization_id": "org_test",
        "acquire": True,
        "expected_runnable_id": "s_attach",
        "download_run_id": "wfr_script_policy",
        "task_id": "tsk_script_policy",
        "workflow_run_id": "wfr_script_policy",
        "url": None,
        "workflow_permanent_id": "wpid_script_policy",
        "expected_runnable_generation_id": "gen_attach",
    }
    assert pbs_state.get_or_create_page.await_args.kwargs["browser_session_id"] == "pbs_attach"
    assert pbs_state.get_or_create_page.await_args.kwargs["organization_id"] == "org_test"
    assert pbs_state.get_or_create_page.await_args.kwargs["task_id"] == "tsk_script_policy"
    assert pbs_state.get_or_create_page.await_args.kwargs["workflow_run_id"] == "wfr_script_policy"
    assert pbs_state.get_or_create_page.await_args.kwargs["workflow_permanent_id"] == "wpid_script_policy"


@pytest.mark.asyncio
async def test_attached_run_renews_the_session_activity_lease() -> None:
    # Only the CDP proxy wrote last_activity_at, so a run attached off-proxy read as never-active and
    # its session was closed mid-step (SKY-15568).
    manager = RealBrowserManager()
    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch.object(real_browser_manager, "SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS", 0.01),
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(return_value="gen_renew")
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        touch = AsyncMock()
        mock_app.DATABASE.browser_sessions.touch_last_activity = touch

        try:
            await manager.get_or_create_for_script(
                script_id="s_renew",
                browser_session_id="pbs_renew",
                organization_id="org_test",
            )

            await asyncio.sleep(0.05)
            assert touch.await_args_list.count(call("pbs_renew")) > 0

            # A failed release keeps the lease for cleanup attribution; renewal must still stop there.
            mock_app.PERSISTENT_SESSIONS_MANAGER.release_browser_session = AsyncMock(return_value=False)
            await manager._release_persistent_session(
                "pbs_renew", "org_test", manager._persistent_session_leases["s_renew"], "s_renew"
            )
            assert "s_renew" in manager._persistent_session_leases, "the lease is retained on a failed release"

            touch.reset_mock()
            await asyncio.sleep(0.05)
            assert touch.await_args_list == []

            # A successful release drops the lease and its marker, and the renewer exits with nothing left.
            pbs_state.close = AsyncMock()
            pbs_state.browser_artifacts.traces_dir = None
            mock_app.PERSISTENT_SESSIONS_MANAGER.release_browser_session = AsyncMock(return_value=True)
            await manager.cleanup_for_script("s_renew", browser_session_id="pbs_renew", organization_id="org_test")
            assert "s_renew" not in manager._persistent_session_leases
            assert manager._released_session_ids == set()
            await asyncio.sleep(0.05)
            assert manager._session_activity_renewer is not None and manager._session_activity_renewer.done()
        finally:
            if manager._session_activity_renewer is not None:
                manager._session_activity_renewer.cancel()
                await asyncio.gather(manager._session_activity_renewer, return_exceptions=True)


async def _let_the_renewer_run() -> None:
    """Yield enough times for the renewal task to reach its next wait, without a wall-clock sleep."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_session_activity_is_stamped_at_attach_not_an_interval_later() -> None:
    # The renewer waited out a full interval before its first write, so work shorter than the interval
    # never stamped at all and an attach landing near the end of a session's base budget was killed
    # mid-action anyway (SKY-16256). The interval here is long enough that any wait before the first
    # stamp fails the test.
    manager = RealBrowserManager()
    pbs_state = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch.object(real_browser_manager, "SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS", 600.0),
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(return_value="gen_attach")
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        touch = AsyncMock()
        mock_app.DATABASE.browser_sessions.touch_last_activity = touch

        try:
            await manager.get_or_create_for_script(
                script_id="s_first", browser_session_id="pbs_first", organization_id="org_test"
            )
            await _let_the_renewer_run()
            assert touch.await_args_list == [call("pbs_first")]

            # A session attaching while the renewer is already waiting must not sit out the rest of
            # that interval for its own first stamp either.
            await manager.get_or_create_for_script(
                script_id="s_second", browser_session_id="pbs_second", organization_id="org_test"
            )
            await _let_the_renewer_run()
            assert call("pbs_second") in touch.await_args_list
        finally:
            if manager._session_activity_renewer is not None:
                manager._session_activity_renewer.cancel()
                await asyncio.gather(manager._session_activity_renewer, return_exceptions=True)


@pytest.mark.asyncio
async def test_session_activity_cadence_is_not_reset_by_new_attaches() -> None:
    manager = RealBrowserManager()
    steady_stamps: list[float] = []

    async def touch(session_id: str) -> None:
        if session_id == "pbs_steady":
            steady_stamps.append(asyncio.get_running_loop().time())

    with (
        patch_browser_manager_app() as mock_app,
        patch.object(real_browser_manager, "SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS", 0.4),
    ):
        mock_app.DATABASE.browser_sessions.touch_last_activity = AsyncMock(side_effect=touch)
        try:
            await manager.begin_session_activity_renewal("pbs_steady")
            await asyncio.sleep(0.3)
            await manager.begin_session_activity_renewal("pbs_wakeup_1")
            await asyncio.sleep(0.3)
            await manager.begin_session_activity_renewal("pbs_wakeup_2")
            await asyncio.sleep(0.45)

            assert len(steady_stamps) >= 3
            assert max(right - left for left, right in pairwise(steady_stamps)) < 0.55
        finally:
            for session_id in ("pbs_steady", "pbs_wakeup_1", "pbs_wakeup_2"):
                manager.end_session_activity_renewal(session_id)
            if manager._session_activity_renewer is not None:
                await asyncio.gather(manager._session_activity_renewer, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_failed_first_activity_stamp_still_starts_the_renewer() -> None:
    manager = RealBrowserManager()
    touch = AsyncMock(side_effect=[RuntimeError("database is down"), None])

    with patch_browser_manager_app() as mock_app:
        mock_app.DATABASE.browser_sessions.touch_last_activity = touch
        try:
            with pytest.raises(RuntimeError):
                await manager.begin_session_activity_renewal("pbs_unstamped")
            await _let_the_renewer_run()
            assert touch.await_args_list == [call("pbs_unstamped"), call("pbs_unstamped")]
        finally:
            manager.end_session_activity_renewal("pbs_unstamped")
            if manager._session_activity_renewer is not None:
                await asyncio.gather(manager._session_activity_renewer, return_exceptions=True)


def test_session_activity_renewer_recreates_event_for_a_new_loop() -> None:
    manager = RealBrowserManager()
    stamps: list[Any] = []

    async def run_once() -> None:
        with patch_browser_manager_app() as mock_app:
            touch = AsyncMock()
            mock_app.DATABASE.browser_sessions.touch_last_activity = touch
            await manager.begin_session_activity_renewal("pbs_loop")
            await _let_the_renewer_run()
            assert touch.await_args_list == [call("pbs_loop")]
            stamps.extend(touch.await_args_list)
            manager.end_session_activity_renewal("pbs_loop")
            assert manager._session_activity_renewer is not None
            await manager._session_activity_renewer

    asyncio.run(run_once())
    asyncio.run(run_once())
    assert stamps == [call("pbs_loop"), call("pbs_loop")]


@pytest.mark.asyncio
async def test_close_propagates_cancellation_while_waiting_for_renewer() -> None:
    manager = RealBrowserManager()
    renewer_cancelled = asyncio.Event()

    async def blocked_renewer() -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            renewer_cancelled.set()
            await asyncio.Future()

    manager._session_activity_renewer = asyncio.create_task(blocked_renewer())
    close_task = asyncio.create_task(manager.close())
    await renewer_cancelled.wait()
    close_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await close_task


@pytest.mark.asyncio
async def test_failed_script_acquisition_leaves_no_live_session_behind() -> None:
    # A cold/evicted session fails closed. The in-flight marker must not outlive the attempt, or a run
    # that never started would protect the session from the reaper forever.
    manager = RealBrowserManager()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(return_value="gen_cold")
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=None)

        with pytest.raises(MissingBrowserStateForBrowserSession):
            await manager.get_or_create_for_script(
                script_id="s_cold",
                browser_session_id="pbs_cold",
                organization_id="org_test",
            )

    assert manager.live_session_runnable_ids() == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "release_outcome",
    [{"return_value": False}, {"side_effect": RuntimeError("db unreachable")}],
    ids=["cas_miss", "raises"],
)
async def test_script_cleanup_drops_lease_even_when_release_fails(
    monkeypatch: pytest.MonkeyPatch,
    release_outcome: dict,
) -> None:
    # Unlike a workflow run, a script's cleanup runs once at run_script's terminal boundary, so
    # nothing re-invokes it to retry a failed release — retaining the lease can only strand it. The
    # reaper reads that lease as "still running" and would skip the session forever, so drop the
    # lease either way and leave the still-occupied row to the reaper.
    script_id = "s_release_failed"
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.close = AsyncMock(return_value=False)
    manager.pages[script_id] = browser_state
    manager._persistent_session_leases[script_id] = _PersistentSessionLease(
        session_id="pbs_release_failed",
        organization_id="org_test",
        runnable_id=script_id,
        browser_state=browser_state,
    )
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(**release_outcome)
    monkeypatch.setattr(real_browser_manager, "app", MagicMock(PERSISTENT_SESSIONS_MANAGER=sessions))

    await manager.cleanup_for_script(
        script_id,
        close_browser_on_completion=False,
        browser_session_id="pbs_release_failed",
        organization_id="org_test",
    )

    assert script_id not in manager._persistent_session_leases
    sessions.release_browser_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_workflow_cleanup_retains_owner_lease_until_release_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_run_id = "wfr_release_retry"
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.close = AsyncMock(return_value=False)
    manager.pages[workflow_run_id] = browser_state
    lease = _PersistentSessionLease(
        session_id="pbs_release_retry",
        organization_id="org_test",
        runnable_id=workflow_run_id,
        browser_state=browser_state,
    )
    manager._persistent_session_leases[workflow_run_id] = lease
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(side_effect=[False, True])
    fake_app = MagicMock(PERSISTENT_SESSIONS_MANAGER=sessions)
    monkeypatch.setattr(real_browser_manager, "app", fake_app)

    await manager.cleanup_for_workflow_run(
        workflow_run_id,
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id="pbs_release_retry",
        organization_id="org_test",
    )

    assert manager._persistent_session_leases[workflow_run_id] is lease
    assert registries.try_stream_ref_inc(workflow_run_id) is False

    await manager.cleanup_for_workflow_run(
        workflow_run_id,
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id="pbs_release_retry",
        organization_id="org_test",
    )

    assert workflow_run_id not in manager._persistent_session_leases
    assert sessions.release_browser_session.await_count == 2
    browser_state.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=False)


@pytest.mark.asyncio
async def test_pbs_cleanup_is_release_only_not_terminal_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PBS lifetime is distributed — owned by runnable_id + generation CAS across Pods, not by this
    process. Even when the local non-PBS sharing predicate sees no other alias (``shared=False``,
    i.e. "this process could close it"), a cleanup carrying a browser_session_id must NOT terminal-
    close the remote browser: it detaches the local driver (``release_driver=False``) and releases
    occupancy only through the expected-owner CAS (PBS/non-PBS boundary)."""
    workflow_run_id = "wr_pbs_owner"
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.close = AsyncMock(return_value=False)
    manager.pages[workflow_run_id] = browser_state
    lease = _PersistentSessionLease(
        session_id="pbs_owner",
        organization_id="org_test",
        runnable_id=workflow_run_id,
        browser_state=browser_state,
    )
    manager._persistent_session_leases[workflow_run_id] = lease
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(return_value=True)
    monkeypatch.setattr(real_browser_manager, "app", MagicMock(PERSISTENT_SESSIONS_MANAGER=sessions))

    await manager.cleanup_for_workflow_run(
        workflow_run_id,
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id="pbs_owner",
        organization_id="org_test",
    )

    browser_state.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=False)
    sessions.release_browser_session.assert_awaited_once_with(
        session_id="pbs_owner",
        organization_id="org_test",
        expected_runnable_id=workflow_run_id,
        expected_runnable_generation_id=None,
        expected_browser_state=browser_state,
    )
    assert workflow_run_id not in manager._persistent_session_leases


@pytest.mark.asyncio
async def test_pbs_adoption_rebinds_download_dir_to_run_id() -> None:
    """Adopting a persistent session must rebind its CDP download dir to the run's id (SKY-11083)."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_adopt")

    adopted_browser = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context.browser = adopted_browser
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url=None,
            browser_session_id="bs_adopt",
        )
        mock_rebind.assert_awaited_once_with(adopted_browser, run_id="wfr_adopt")
        mock_rebind.reset_mock()
        await real_browser_manager._rebind_pbs_download_dir(pbs_state, workflow_run.workflow_run_id, "bs_adopt")
        mock_rebind.assert_not_awaited()


@pytest.mark.asyncio
async def test_pbs_adoption_rebinds_download_dir_without_an_interceptor() -> None:
    """A Skyvern-hosted session binds no interceptor, so it is rebind_download_dir's
    Browser.setDownloadBehavior branch that moves it off the session-scoped connect-time path.
    SimpleNamespace, not MagicMock: the latter auto-creates the interceptor attribute."""
    adopted_browser = MagicMock()
    browser_context = SimpleNamespace(browser=adopted_browser)
    # A real BrowserState always carries browser_artifacts; default RUN_DIR keeps today's rebind path.
    pbs_state = SimpleNamespace(browser_context=browser_context, browser_artifacts=BrowserArtifacts())

    with patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind:
        await real_browser_manager._rebind_pbs_download_dir(pbs_state, "wfr_own_infra", "bs_own_infra")
        mock_rebind.assert_awaited_once_with(adopted_browser, run_id="wfr_own_infra")

        mock_rebind.reset_mock()
        await real_browser_manager._rebind_pbs_download_dir(pbs_state, "wfr_own_infra", "bs_own_infra")
        mock_rebind.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_workflow_adoption_keeps_lease_identity_separate_from_download_run_id() -> None:
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wr_owner")
    workflow_run.workflow_permanent_id = "wpid_owner"
    adopted_browser = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context.browser = adopted_browser
    pbs_state.browser_context._skyvern_cdp_download_interceptor = MagicMock()
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
        skyvern_context.scoped(
            SkyvernContext(
                organization_id="org_test",
                workflow_run_id="wr_owner",
                run_id="task_v2_run",
            )
        ),
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            browser_session_id="pbs_nested",
            navigate=False,
        )

    mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.assert_awaited_once_with(
        "pbs_nested",
        acquire=True,
        organization_id="org_test",
        expected_runnable_id="wr_owner",
        download_run_id="task_v2_run",
        task_id=None,
        workflow_run_id="wr_owner",
        url=None,
        workflow_permanent_id="wpid_owner",
    )
    mock_rebind.assert_awaited_once_with(adopted_browser, run_id="task_v2_run")
    assert manager._persistent_session_leases["wr_owner"].runnable_id == "wr_owner"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_remote_interceptor", [True, False])
async def test_pbs_task_adoption_rebinds_regardless_of_remote_interceptor(has_remote_interceptor: bool) -> None:
    """Own-infra sessions carry no interceptor and are rebound through setDownloadBehavior; skipping
    them would leave their downloads in the session-scoped connect-time dir, which collection
    (get_download_dir(run_id)) never reads."""
    manager = RealBrowserManager()
    task = make_task("tsk_adopt")
    task.workflow_permanent_id = "wpid_task"
    adopted_browser = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context.browser = adopted_browser
    pbs_state.browser_context._skyvern_cdp_download_interceptor = MagicMock() if has_remote_interceptor else None
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch(
            "skyvern.webeye.real_browser_manager._rebind_pbs_download_dir",
            new_callable=AsyncMock,
        ) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(return_value=None)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        await manager.get_or_create_for_task(task, browser_session_id="bs_adopt")

    mock_rebind.assert_awaited_once_with(pbs_state, "tsk_adopt", "bs_adopt")
    mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session.assert_awaited_once_with(
        browser_session_id="bs_adopt",
        runnable_type="task",
        runnable_id="tsk_adopt",
        organization_id="org_test",
        expected_runnable_generation_id=None,
    )
    mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.assert_awaited_once_with(
        "bs_adopt",
        acquire=True,
        organization_id="org_test",
        expected_runnable_id="tsk_adopt",
        download_run_id="tsk_adopt",
        task_id="tsk_adopt",
        workflow_run_id=None,
        url="https://example.com",
        workflow_permanent_id="wpid_task",
    )


@pytest.mark.asyncio
async def test_workflow_task_inherits_workflow_session_lease_without_beginning_task_lease() -> None:
    manager = RealBrowserManager()
    task = make_task("tsk_child", workflow_run_id="wr_owner")
    pbs_state = MagicMock()
    pbs_state.browser_context._skyvern_cdp_download_interceptor = None
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)

        await manager.get_or_create_for_task(task, browser_session_id="bs_workflow")

    mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session.assert_not_awaited()
    mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.assert_awaited_once_with(
        "bs_workflow",
        acquire=True,
        organization_id="org_test",
        expected_runnable_id="wr_owner",
        download_run_id="wr_owner",
        task_id="tsk_child",
        workflow_run_id=None,
        url="https://example.com",
        workflow_permanent_id=None,
    )
    lease = manager._persistent_session_leases["wr_owner"]
    assert lease.runnable_id == "wr_owner"
    assert lease.browser_state is pbs_state


@pytest.mark.asyncio
async def test_pbs_adoption_skips_rebind_when_no_browser() -> None:
    """Rebind must no-op when the adopted context exposes no owning browser (e.g. launch_persistent_context)."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_no_browser")

    pbs_state = MagicMock()
    pbs_state.browser_context.browser = None
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url=None,
            browser_session_id="bs_no_browser",
        )

    mock_rebind.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_pbs_workflow_run_does_not_rebind() -> None:
    """The own-browser (no browser_session_id) path must run zero new download-rebind code (SKY-11083 regression guard)."""
    manager = RealBrowserManager()
    parent_state = MagicMock()
    parent_state.get_working_page = AsyncMock(return_value=MagicMock())
    manager.pages["wfr_parent"] = parent_state

    workflow_run = make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")

    with patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind:
        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url=None,
            browser_session_id=None,
        )

    assert result is parent_state
    mock_rebind.assert_not_awaited()


@pytest.mark.asyncio
async def test_pbs_adoption_skips_rebind_when_session_dir_binding() -> None:
    """A provider-owned remote binding must preserve the provider-selected destination: the run-dir
    rebind must be skipped."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_session")

    adopted_browser = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context.browser = adopted_browser
    pbs_state.browser_artifacts.download_binding = DownloadBinding.SESSION_DIR
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url=None,
            browser_session_id="bs_session",
        )

    mock_rebind.assert_not_awaited()


@pytest.mark.asyncio
async def test_pbs_adoption_rebinds_when_run_dir_binding() -> None:
    """A RUN_DIR (local/OSS) adopted session keeps today's rebind: it is the only delivery path there."""
    manager = RealBrowserManager()
    workflow_run = make_workflow_run("wfr_run_dir")

    adopted_browser = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context.browser = adopted_browser
    pbs_state.browser_artifacts.download_binding = DownloadBinding.RUN_DIR
    pbs_state.get_working_page = AsyncMock(return_value=None)
    pbs_state.get_or_create_page = AsyncMock()

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url=None,
            browser_session_id="bs_run_dir",
        )

    mock_rebind.assert_awaited_once_with(adopted_browser, run_id="wfr_run_dir")


def _stale_pbs_browser_state(*, navigate_exc: Exception) -> MagicMock:
    state = MagicMock()
    page = MagicMock()
    state.get_working_page = AsyncMock(return_value=page)
    state.navigate_to_url = AsyncMock(side_effect=navigate_exc)
    state.browser_context = MagicMock()
    state.browser_context.browser = MagicMock()
    return state


def _fresh_pbs_browser_state() -> MagicMock:
    state = MagicMock()
    page = MagicMock()
    state.get_working_page = AsyncMock(return_value=page)
    state.navigate_to_url = AsyncMock()
    state.get_or_create_page = AsyncMock()
    state.browser_context = MagicMock()
    state.browser_context.browser = MagicMock()
    return state


@pytest.mark.asyncio
async def test_pbs_navigate_evicts_and_retries_on_connection_closed_driver_error() -> None:
    """When the cached PBS BrowserState's first ``Page.goto`` raises
    ``FailedToNavigateToUrl`` with ``Connection closed while reading from the driver``,
    the manager must evict the cached entry, re-fetch a fresh BrowserState from
    ``PERSISTENT_SESSIONS_MANAGER``, and retry navigation once before surfacing the
    failure to the workflow run."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    fresh = _fresh_pbs_browser_state()
    workflow_run = make_workflow_run("wfr_pbs")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[stale, fresh])
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="pbs_abc",
        )

    assert result is fresh
    mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state.assert_awaited_once_with(
        "pbs_abc",
        organization_id=workflow_run.organization_id,
        expected=stale,
    )
    assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_count == 2
    fresh.navigate_to_url.assert_awaited_once()


@pytest.mark.asyncio
async def test_pbs_navigate_does_not_retry_on_unrelated_error() -> None:
    """The evict-and-reconnect path is scoped to the cached-dead-CDP signal. A generic
    navigation failure (e.g. DNS error) must still bubble up so callers can route the
    real failure without an additional evict+reconnect cycle."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="net::ERR_NAME_NOT_RESOLVED",
        )
    )
    workflow_run = make_workflow_run("wfr_pbs")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=stale)
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with pytest.raises(FailedToNavigateToUrl):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_abc",
            )

    mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state.assert_not_awaited()
    assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_count == 1


@pytest.mark.asyncio
async def test_pbs_navigate_does_not_evict_on_page_only_close() -> None:
    """``Target page, context or browser has been closed`` is overloaded — Playwright
    surfaces it for page-only or context-only closes too, not just a dead CDP transport.
    The recovery path must NOT evict the cached PBS on this signal; doing so would tear
    down a healthy remote BrowserContext over a recoverable page-level state. Only the
    explicit driver-level ``Connection closed while reading from the driver`` should
    trigger the evict + reconnect path."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Target page, context or browser has been closed",
        )
    )
    workflow_run = make_workflow_run("wfr_pbs")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=stale)
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        with pytest.raises(FailedToNavigateToUrl, match="Target page, context or browser"):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_abc",
            )

    mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state.assert_not_awaited()
    # Single get_browser_state — no refetch, since the page-only close did not trigger
    # the evict + reconnect path.
    assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_count == 1


@pytest.mark.asyncio
async def test_pbs_recovery_path_passes_expected_state_to_public_evict() -> None:
    """The cached-CDP recovery path's evict must pass the stale ``BrowserState`` so the
    manager can skip closing a fresh wrapper that a parallel coroutine just stored.
    Without the ``expected`` argument, the public evict would unconditionally pop and
    close whatever sits in the cache."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    fresh = _fresh_pbs_browser_state()
    workflow_run = make_workflow_run("wfr_pbs")

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock),
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[stale, fresh])
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="pbs_abc",
        )

    mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state.assert_awaited_once_with(
        "pbs_abc",
        organization_id=workflow_run.organization_id,
        expected=stale,
    )


@pytest.mark.asyncio
async def test_pbs_recovery_path_rebinds_download_dir_on_fresh_browser() -> None:
    """The cached-CDP recovery path replaces ``browser_state`` with a fresh CDP
    connection from ``PERSISTENT_SESSIONS_MANAGER``. The fresh state inherits the
    persistent-session download path, so artifacts would otherwise be saved under the
    session binding instead of the workflow-run directory. The manager must rerun
    ``rebind_download_dir`` on the fresh browser before retrying navigation."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    fresh = _fresh_pbs_browser_state()
    workflow_run = make_workflow_run("wfr_pbs")

    with (
        patch_browser_manager_app() as mock_app,
        patch("skyvern.webeye.real_browser_manager.rebind_download_dir", new_callable=AsyncMock) as mock_rebind,
    ):
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[stale, fresh])
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="pbs_abc",
        )

    assert mock_rebind.await_count == 2
    rebind_browsers = [call.args[0] for call in mock_rebind.await_args_list]
    assert stale.browser_context.browser in rebind_browsers
    assert fresh.browser_context.browser in rebind_browsers


@pytest.mark.asyncio
async def test_pbs_navigate_skips_recovery_when_manager_cannot_reconnect() -> None:
    """The cached-CDP evict+reconnect path only works against managers whose
    ``get_browser_state`` reconnects after an evict. ``DefaultPersistentSessionsManager``'s
    ``get_browser_state`` is a pure in-memory dict lookup — evicting drops the only
    BrowserState, the refetch returns None, and the recovery path re-raises with the
    cache already torn down (so ``close_session`` profile/video cleanup later finds
    nothing). Skip the evict when the manager reports it cannot reconnect; the original
    ``FailedToNavigateToUrl`` bubbles up unchanged and the cache is preserved."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    workflow_run = make_workflow_run("wfr_pbs")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=stale)
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()
        # Manager reports it cannot reconnect after evict (OSS default impl shape).
        mock_app.PERSISTENT_SESSIONS_MANAGER.supports_evict_and_reconnect = MagicMock(return_value=False)

        with pytest.raises(FailedToNavigateToUrl, match="Connection closed"):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run,
                url="https://example.com",
                browser_session_id="pbs_abc",
            )

    mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state.assert_not_awaited()
    # Single get_browser_state call — no refetch, since recovery was skipped.
    assert mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state.await_count == 1


@pytest.mark.asyncio
async def test_pbs_recovery_falls_through_to_get_or_create_page_when_fresh_state_has_no_page() -> None:
    """When evict+reconnect succeeds but the fresh ``BrowserState`` has no working
    page (e.g. the prior context closed its last tab during the dead-CDP window, or
    the new connection landed on an empty target), the recovery path must NOT re-raise
    the original navigation error. The normal-path ``get_or_create_page`` below the
    PBS branch can produce a page and navigate to the URL — mirror that so a
    recoverable session is not failed."""
    from skyvern.exceptions import FailedToNavigateToUrl

    manager = RealBrowserManager()
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    fresh = _fresh_pbs_browser_state()
    # Fresh CDP connection has no current page.
    fresh.get_working_page = AsyncMock(return_value=None)
    workflow_run = make_workflow_run("wfr_pbs")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[stale, fresh])
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        result = await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="pbs_abc",
        )

    assert result is fresh
    # The outer normal-path get_or_create_page must run with the URL so the
    # fresh CDP connection acquires a page and lands on the target.
    fresh.get_or_create_page.assert_awaited_once()
    create_call = fresh.get_or_create_page.await_args
    assert create_call.kwargs.get("url") == "https://example.com"
    # We never re-attempted navigate_to_url on the fresh state (no page to use).
    fresh.navigate_to_url.assert_not_awaited()


class _EngineUnderTestError(Exception):
    pass


class _EngineUnderTestTimeout(_EngineUnderTestError):
    pass


@pytest.mark.asyncio
async def test_create_browser_state_stamps_resolved_engine_selection() -> None:
    """The exact BrowserEngineSelection resolved at the manager's ownership boundary
    (get_or_resolve_engine_selection) must be the identical object pinned on the constructed
    RealBrowserState, so a run's recovery/classification code binds to THIS run's engine identity
    rather than a rebuilt or dropped selection."""
    manager = RealBrowserManager()
    fake_pw = MagicMock()
    selection = BrowserEngineSelection(
        name="engine-under-test",
        start_driver=AsyncMock(return_value=fake_pw),
        error_type=_EngineUnderTestError,
        timeout_error_type=_EngineUnderTestTimeout,
        metadata=BrowserEngineMetadata(name="engine-under-test", version="0.0.0"),
        selection_reason="test",
    )

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ) as create_browser_context,
    ):
        state = await manager._create_browser_state(
            workflow_run_id="wr_engine_stamp",
            organization_id="org_test",
            browser_session_id="pbs_engine_stamp",
        )

    assert state.engine_selection is selection
    assert state.pw is fake_pw
    selection.start_driver.assert_awaited_once()
    assert create_browser_context.await_args.kwargs["engine_selection"] is selection
    assert create_browser_context.await_args.kwargs["browser_session_id"] == "pbs_engine_stamp"
    assert create_browser_context.await_args.kwargs["_reconcile_persistent_init_scripts"] is True


@pytest.mark.asyncio
async def test_repair_forwards_pinned_engine_selection() -> None:
    selection = BrowserEngineSelection(
        name="engine-under-test",
        start_driver=AsyncMock(),
        error_type=_EngineUnderTestError,
        timeout_error_type=_EngineUnderTestTimeout,
        metadata=BrowserEngineMetadata(name="engine-under-test", version="0.0.0"),
        selection_reason="test",
    )
    state = RealBrowserState(
        pw=MagicMock(),
        browser_context=None,
        engine_selection=selection,
    )
    context = MagicMock()
    context.pages = []

    with (
        patch(
            "skyvern.webeye.real_browser_state.BrowserContextFactory.create_browser_context",
            AsyncMock(return_value=(context, BrowserArtifacts(), None)),
        ) as create_browser_context,
        patch.object(state, "get_working_page", AsyncMock(return_value=MagicMock())),
    ):
        await state.check_and_fix_state()

    assert create_browser_context.await_args.kwargs["engine_selection"] is selection


@pytest.mark.asyncio
async def test_a_read_only_state_rebuilds_from_a_profile_copy_and_still_deletes_the_old_copy() -> None:
    old_copy_cleanup = AsyncMock()
    new_copy_cleanup = AsyncMock()
    state = RealBrowserState(pw=MagicMock(), browser_context=None, browser_cleanup=old_copy_cleanup)
    state.profile_read_only = True
    context = MagicMock()
    context.pages = []

    with (
        patch(
            "skyvern.webeye.real_browser_state.BrowserContextFactory.create_browser_context",
            AsyncMock(return_value=(context, BrowserArtifacts(), new_copy_cleanup)),
        ) as create_browser_context,
        patch.object(state, "get_working_page", AsyncMock(return_value=MagicMock())),
    ):
        await state.check_and_fix_state(browser_profile_id="bp_saved")

    assert create_browser_context.await_args.kwargs["profile_read_only"] is True
    await state._run_browser_cleanup_bounded()
    old_copy_cleanup.assert_awaited_once()
    new_copy_cleanup.assert_awaited_once()


class _EngE(Exception):
    pass


class _EngT(_EngE):
    pass


def _engine_sel(
    name: str,
    *,
    boot_fallback: BrowserEngineSelection | None = None,
    start=None,
) -> BrowserEngineSelection:
    async def _ok_start() -> MagicMock:
        driver = MagicMock()
        driver.stop = AsyncMock()
        return driver

    return BrowserEngineSelection(
        name=name,
        start_driver=start or _ok_start,
        error_type=_EngE,
        timeout_error_type=_EngT,
        metadata=BrowserEngineMetadata(name=name, version=None),
        selection_reason="test",
        boot_fallback_selection=boot_fallback,
    )


def _install_owner(manager: RealBrowserManager, run_key: str, selection: BrowserEngineSelection):
    resolved = asyncio.get_event_loop().create_future()
    resolved.set_result(selection)
    owner = real_browser_manager._EngineSelectionOwner(resolved)
    manager._engine_owners[run_key] = owner
    return owner


def _failing_start(message: str):
    async def _boom():
        raise RuntimeError(message)

    return _boom


@pytest.mark.asyncio
async def test_boot_fallback_driver_start_failure_falls_back_once_and_repins() -> None:
    manager = RealBrowserManager()
    classical = _engine_sel("playwright")
    rustwright = _engine_sel("rustwright", boot_fallback=classical, start=_failing_start("start boom"))
    _install_owner(manager, "wr_1", rustwright)
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=rustwright)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
    ):
        state = await manager._create_browser_state(workflow_run_id="wr_1", engine_run_key="wr_1")
    assert state.engine_selection.name == "playwright"
    pinned = manager._engine_owners["wr_1"].task.result()
    assert pinned.name == "playwright"
    assert pinned.boot_fallback_selection is None  # classical fallback carries no further fallback


@pytest.mark.asyncio
async def test_boot_fallback_context_bootstrap_error_falls_back_once() -> None:
    manager = RealBrowserManager()
    classical = _engine_sel("playwright")
    rustwright = _engine_sel("rustwright", boot_fallback=classical)
    _install_owner(manager, "wr_1", rustwright)

    calls: list[str] = []

    async def _create(pw, **kwargs):
        calls.append(kwargs["engine_selection"].name)
        if kwargs["engine_selection"].name == "rustwright":
            raise BrowserEngineBootstrapError("rustwright launch failed")
        return (MagicMock(), BrowserArtifacts(), None)

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=rustwright)),
        patch.object(real_browser_manager.BrowserContextFactory, "create_browser_context", _create),
    ):
        state = await manager._create_browser_state(workflow_run_id="wr_1", engine_run_key="wr_1")
    assert state.engine_selection.name == "playwright"
    assert calls == ["rustwright", "playwright"]  # one hop only


@pytest.mark.asyncio
async def test_boot_fallback_stripped_on_successful_rustwright_commit() -> None:
    manager = RealBrowserManager()
    classical = _engine_sel("playwright")
    rustwright = _engine_sel("rustwright", boot_fallback=classical)
    _install_owner(manager, "wr_1", rustwright)
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=rustwright)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
    ):
        state = await manager._create_browser_state(workflow_run_id="wr_1", engine_run_key="wr_1")
    assert state.engine_selection.name == "rustwright"
    # Commit-strip: a later same-run recreation reuses rustwright but can no longer fall back.
    pinned = manager._engine_owners["wr_1"].task.result()
    assert pinned.name == "rustwright"
    assert pinned.boot_fallback_selection is None


@pytest.mark.asyncio
async def test_classical_fallback_failure_propagates_with_no_second_hop() -> None:
    manager = RealBrowserManager()
    classical = _engine_sel("playwright", start=_failing_start("classical boom"))
    rustwright = _engine_sel("rustwright", boot_fallback=classical, start=_failing_start("rustwright boom"))
    _install_owner(manager, "wr_1", rustwright)
    with patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=rustwright)):
        with pytest.raises(RuntimeError, match="classical boom"):
            await manager._create_browser_state(workflow_run_id="wr_1", engine_run_key="wr_1")


@pytest.mark.asyncio
async def test_non_fallback_driver_start_failure_propagates_unchanged() -> None:
    # Default path preserved: a selection with no boot fallback that fails to start propagates as before.
    manager = RealBrowserManager()
    plain = _engine_sel("playwright", start=_failing_start("start boom"))
    _install_owner(manager, "wr_1", plain)
    with patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=plain)):
        with pytest.raises(RuntimeError, match="start boom"):
            await manager._create_browser_state(workflow_run_id="wr_1", engine_run_key="wr_1")


@pytest.mark.asyncio
async def test_repin_engine_selection_is_guarded_against_resurrection() -> None:
    manager = RealBrowserManager()
    # Missing owner: repin must not create one.
    manager._repin_engine_selection("absent", _engine_sel("playwright"))
    assert "absent" not in manager._engine_owners
    # Terminal owner: repin must not replace its task (no resurrection of a torn-down run).
    owner = _install_owner(manager, "wr_t", _engine_sel("rustwright"))
    owner.terminal = True
    original_task = owner.task
    manager._repin_engine_selection("wr_t", _engine_sel("playwright"))
    assert manager._engine_owners["wr_t"].task is original_task
    # Ephemeral resource (run_key None): no-op, no error.
    manager._repin_engine_selection(None, _engine_sel("playwright"))


def _fake_cleanup_state() -> MagicMock:
    state = MagicMock()
    state.close = AsyncMock(return_value=True)
    state.browser_context = None
    state.browser_artifacts.traces_dir = None
    state.browser_cleanup = object()
    return state


def _close_true_count(state: MagicMock) -> int:
    return sum(1 for call in state.close.await_args_list if call.kwargs.get("close_browser_on_completion") is True)


@contextmanager
def _live_workflow_run_contexts(*run_ids: str) -> Iterator[None]:
    """Control the process-local run-liveness signal the non-PBS sharing predicate consults: only
    the given run ids read as live, every other wr_ alias is treated as a ghost. Backs the C1 fix —
    a forward-synced parent key whose run is not live here must not veto the terminal close."""
    wcm = forge_app.WORKFLOW_CONTEXT_MANAGER
    live = set(run_ids)
    original = wcm.has_workflow_run_context
    wcm.has_workflow_run_context = lambda workflow_run_id: workflow_run_id in live
    try:
        yield
    finally:
        wcm.has_workflow_run_context = original


@pytest.mark.asyncio
async def test_cleanup_same_run_alias_and_ghost_alias_closes_browser_once() -> None:
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_1"] = state
    manager.pages["tsk_1"] = state
    manager.pages["tsk_ghost"] = state

    result = await manager.cleanup_for_workflow_run("wr_1", ["tsk_1"], close_browser_on_completion=True)

    assert _close_true_count(state) == 1
    assert result.recording_finalized is True


@pytest.mark.asyncio
async def test_cleanup_ghost_only_alias_absent_from_task_list_still_closes() -> None:
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_1"] = state
    manager.pages["tsk_ghost"] = state

    result = await manager.cleanup_for_workflow_run("wr_1", [], close_browser_on_completion=True)

    assert _close_true_count(state) == 1
    assert result.recording_finalized is True


@pytest.mark.asyncio
async def test_cleanup_genuine_live_parent_sharing_does_not_close_early() -> None:
    # A use_parent_browser_session parent that is genuinely live in THIS process shares the exact
    # BrowserState; the child's terminal cleanup must not close it out from under the live parent.
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_child"] = state
    manager.pages["tsk_c"] = state
    manager.pages["wr_parent"] = state

    with _live_workflow_run_contexts("wr_child", "wr_parent"):
        result = await manager.cleanup_for_workflow_run("wr_child", ["tsk_c"], close_browser_on_completion=True)

    assert _close_true_count(state) == 0
    assert "wr_parent" in manager.pages
    assert result.recording_finalized is False


@pytest.mark.asyncio
async def test_cleanup_ghost_parent_alias_without_live_context_closes_once() -> None:
    # A ghost parent: a child whose parent ran in another process creates a fresh
    # state and forward-syncs pages[wr_parent] = state. The parent is NOT live in this process, so
    # its ghost alias must not veto the child's terminal close — otherwise the browser leaks.
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_child"] = state
    manager.pages["tsk_c"] = state
    manager.pages["wr_parent"] = state  # forward-synced ghost; parent lives in another process

    with _live_workflow_run_contexts("wr_child"):  # only the child is live here
        result = await manager.cleanup_for_workflow_run("wr_child", ["tsk_c"], close_browser_on_completion=True)
        # The ghost parent key is not a live run, so it does not veto the close.
        assert manager._shared_with_another_workflow_run("wr_child", state) is False

    # The browser is closed exactly once instead of leaking behind the ghost parent veto.
    assert _close_true_count(state) == 1
    assert result.recording_finalized is True


@pytest.mark.asyncio
async def test_cleanup_synthetic_ghost_wr_alias_does_not_suppress_close() -> None:
    # A never-cleaned synthetic-run wr_ key (SDK action ghost) aliasing this state has no live
    # context and must not suppress the terminal close.
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_1"] = state
    manager.pages["wr_synthetic_ghost"] = state

    with _live_workflow_run_contexts("wr_1"):
        result = await manager.cleanup_for_workflow_run("wr_1", [], close_browser_on_completion=True)

    assert _close_true_count(state) == 1
    assert result.recording_finalized is True


@pytest.mark.asyncio
async def test_cleanup_task_state_ghost_alias_still_closes_uniformly() -> None:
    # Task-loop uniformity: a distinct task-level state aliased only by a ghost tsk_ key (not a live
    # wr_ run) must still close exactly once — the task-loop predicate is the same liveness-qualified
    # ownership check as the run-level close.
    manager = RealBrowserManager()
    run_state = _fake_cleanup_state()
    task_state = _fake_cleanup_state()
    manager.pages["wr_1"] = run_state
    manager.pages["tsk_a"] = task_state
    manager.pages["tsk_ghost"] = task_state  # ghost alias of the distinct task state

    with _live_workflow_run_contexts("wr_1"):
        await manager.cleanup_for_workflow_run("wr_1", ["tsk_a"], close_browser_on_completion=True)

    assert _close_true_count(run_state) == 1
    assert _close_true_count(task_state) == 1


@pytest.mark.asyncio
async def test_cleanup_separate_task_browser_states_each_close_once() -> None:
    manager = RealBrowserManager()
    run_state = _fake_cleanup_state()
    task_state = _fake_cleanup_state()
    manager.pages["wr_1"] = run_state
    manager.pages["tsk_other"] = task_state
    manager.pages["tsk_run"] = run_state

    await manager.cleanup_for_workflow_run("wr_1", ["tsk_other", "tsk_run"], close_browser_on_completion=True)

    assert _close_true_count(run_state) == 1
    assert _close_true_count(task_state) == 1


@pytest.mark.asyncio
async def test_cleanup_child_workflow_pre_pop_permits_terminal_close() -> None:
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_1"] = state
    manager.pages["wr_child"] = state

    await manager.cleanup_for_workflow_run(
        "wr_1", [], close_browser_on_completion=True, child_workflow_run_ids=["wr_child"]
    )

    assert _close_true_count(state) == 1


@pytest.mark.asyncio
async def test_cleanup_deferred_streams_ghost_alias_defers_close(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    state.browser_artifacts.browser_session_dir = "/tmp/fake_profile"
    manager.pages["wr_1"] = state
    manager.pages["tsk_ghost"] = state

    defer_mock = MagicMock(return_value=True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.persist_session_cookies", AsyncMock())
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.set_deferred_close_params", defer_mock)

    await manager.cleanup_for_workflow_run("wr_1", [], close_browser_on_completion=True)

    defer_mock.assert_called_once_with("wr_1", True, release_driver=None, deferred_browser_state=state, owner=None)
    state.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_task_close_error_is_contained() -> None:
    manager = RealBrowserManager()
    run_state = _fake_cleanup_state()
    bad_state = _fake_cleanup_state()
    bad_state.close = AsyncMock(side_effect=RuntimeError("already closed"))
    ok_state = _fake_cleanup_state()
    manager.pages["wr_1"] = run_state
    manager.pages["tsk_bad"] = bad_state
    manager.pages["tsk_ok"] = ok_state

    result = await manager.cleanup_for_workflow_run("wr_1", ["tsk_bad", "tsk_ok"], close_browser_on_completion=True)

    assert _close_true_count(run_state) == 1
    assert _close_true_count(ok_state) == 1
    assert result.browser_state is run_state


@pytest.mark.asyncio
async def test_pbs_cleanup_release_only_even_with_zero_local_contexts(monkeypatch: pytest.MonkeyPatch) -> None:
    # PBS/non-PBS boundary: with NO live workflow context anywhere and a ghost wr_ alias present, a
    # PBS cleanup must still be release-only. The local-liveness predicate can never drive a PBS
    # terminal close — PBS lifetime is distributed, not decided by this process.
    workflow_run_id = "wr_pbs_zero_ctx"
    manager = RealBrowserManager()
    state = MagicMock()
    state.browser_artifacts.traces_dir = None
    state.close = AsyncMock(return_value=False)
    manager.pages[workflow_run_id] = state
    manager.pages["wr_ghost_local"] = state  # a wr_ alias; irrelevant under the PBS regime
    manager._persistent_session_leases[workflow_run_id] = _PersistentSessionLease(
        session_id="pbs_zero", organization_id="org_test", runnable_id=workflow_run_id, browser_state=state
    )
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(return_value=True)
    monkeypatch.setattr(
        real_browser_manager,
        "app",
        MagicMock(
            PERSISTENT_SESSIONS_MANAGER=sessions,
            WORKFLOW_CONTEXT_MANAGER=MagicMock(has_workflow_run_context=MagicMock(return_value=False)),
        ),
    )

    await manager.cleanup_for_workflow_run(
        workflow_run_id,
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id="pbs_zero",
        organization_id="org_test",
    )

    state.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=False)
    sessions.release_browser_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_pbs_cross_process_stale_cleanup_is_release_cas_noop_and_never_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two processes, one PBS. Ownership has moved to process B (generation gen2, wrapper_b); process A
    # is stale (gen1, wrapper_a). Process A's cleanup must (a) never terminal-close the remote browser
    # and (b) release only through the expected-owner CAS, which rejects its stale identity — so
    # process B's live ownership is untouched (PBS distributed ownership).
    session_id = "pbs_shared"
    wrapper_b = object()
    current_owner = {"runnable_id": "wr_podB", "generation": "gen2", "wrapper": wrapper_b}

    async def release_cas(
        *,
        session_id: str,
        organization_id: str,
        expected_runnable_id: str | None,
        expected_runnable_generation_id: str | None,
        expected_browser_state: object,
    ) -> bool:
        return (
            expected_runnable_id == current_owner["runnable_id"]
            and expected_runnable_generation_id == current_owner["generation"]
            and expected_browser_state is current_owner["wrapper"]
        )

    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(side_effect=release_cas)
    monkeypatch.setattr(real_browser_manager, "app", MagicMock(PERSISTENT_SESSIONS_MANAGER=sessions))

    mgr_a = RealBrowserManager()
    wrapper_a = MagicMock()
    wrapper_a.browser_artifacts.traces_dir = None
    wrapper_a.close = AsyncMock(return_value=False)
    mgr_a.pages["wr_podA"] = wrapper_a
    mgr_a._persistent_session_leases["wr_podA"] = _PersistentSessionLease(
        session_id=session_id,
        organization_id="org_test",
        runnable_id="wr_podA",
        runnable_generation_id="gen1",
        browser_state=wrapper_a,
    )

    await mgr_a.cleanup_for_workflow_run(
        "wr_podA",
        task_ids=[],
        close_browser_on_completion=False,
        browser_session_id=session_id,
        organization_id="org_test",
    )

    # The stale Pod never terminal-closes the remote browser.
    wrapper_a.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=False)
    # It releases with its OWN stale expected-owner tuple, which the CAS rejects.
    release_call = sessions.release_browser_session.await_args
    assert release_call.kwargs["expected_runnable_id"] == "wr_podA"
    assert release_call.kwargs["expected_runnable_generation_id"] == "gen1"
    assert release_call.kwargs["expected_browser_state"] is wrapper_a
    assert (
        await release_cas(
            session_id=session_id,
            organization_id="org_test",
            expected_runnable_id="wr_podA",
            expected_runnable_generation_id="gen1",
            expected_browser_state=wrapper_a,
        )
        is False
    )
    # The live owner (Pod B, gen2, wrapper_b) is still accepted — ownership genuinely moved and holds.
    assert (
        await release_cas(
            session_id=session_id,
            organization_id="org_test",
            expected_runnable_id="wr_podB",
            expected_runnable_generation_id="gen2",
            expected_browser_state=wrapper_b,
        )
        is True
    )


@pytest.mark.asyncio
async def test_pbs_second_occupancy_rejected_leaves_no_local_lease() -> None:
    # A second concurrent runnable attempting to occupy a PBS already held by another runnable is
    # rejected by begin_session's occupancy CAS; the manager propagates and leaves no local lease.
    manager = RealBrowserManager()
    task = make_task("tsk_second", workflow_run_id=None)

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.begin_session = AsyncMock(
            side_effect=BrowserSessionAlreadyOccupiedError("pbs_busy", "wr_first_owner")
        )
        with pytest.raises(BrowserSessionAlreadyOccupiedError):
            await manager.get_or_create_for_task(task=task, browser_session_id="pbs_busy")

    assert manager.live_session_runnable_ids() == set()


@pytest.mark.asyncio
async def test_address_only_cleanup_preserves_remote_and_defers_local_driver_with_zero_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Broad PBS, remote-address form: a caller-provided remote browser has no DB session lease, so the
    # service gate hands cleanup close_browser_on_completion=False. Even with a ghost wr_ alias and NO
    # live workflow context anywhere, the manager must keep the remote browser alive — close(False) —
    # and pass release_driver=None so the state stops only its own per-run local driver via
    # release_driver_on_close. Local liveness must never terminal-close the durable remote browser.
    manager = RealBrowserManager()
    state = _fake_cleanup_state()
    manager.pages["wr_addr"] = state
    manager.pages["wr_ghost_local"] = state  # ghost wr_ alias; not a live run
    monkeypatch.setattr(
        real_browser_manager,
        "app",
        MagicMock(WORKFLOW_CONTEXT_MANAGER=MagicMock(has_workflow_run_context=MagicMock(return_value=False))),
    )

    await manager.cleanup_for_workflow_run("wr_addr", [], close_browser_on_completion=False)

    state.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=None)
    assert _close_true_count(state) == 0


@pytest.mark.asyncio
async def test_address_only_cross_pod_stale_cleanup_never_terminal_closes_durable_browser() -> None:
    # Two Pods hold different local wrappers for the same durable remote browser reached by
    # browser_address (no session id, no lease). Pod A's cleanup must never terminal-close the durable
    # browser and must not touch Pod B's wrapper — the remote browser is owned by neither process.
    mgr_a = RealBrowserManager()
    wrapper_a = _fake_cleanup_state()
    mgr_a.pages["wr_podA"] = wrapper_a

    wrapper_b = _fake_cleanup_state()  # Pod B's independent wrapper for the same remote browser

    with _live_workflow_run_contexts():  # nothing is live in Pod A's process
        await mgr_a.cleanup_for_workflow_run("wr_podA", [], close_browser_on_completion=False)

    # The durable remote browser is preserved: close(False), never a terminal close.
    wrapper_a.close.assert_awaited_once_with(close_browser_on_completion=False, release_driver=None)
    assert _close_true_count(wrapper_a) == 0
    # Pod B's wrapper is entirely untouched by Pod A's cleanup.
    wrapper_b.close.assert_not_awaited()


def test_the_browser_manager_never_drags_in_the_http_route_layer() -> None:
    """Importing this module once cost ~476MB at first measurement, because one import reached into
    the `routes` package for a streaming registry and `routes/__init__` eagerly builds the whole API
    surface (FastAPI, the copilot stack, the openai-agents SDK). Every worker pod paid that to run
    zero routes. The registry now lives in `skyvern.forge.sdk.streaming`; this pins the graph so the
    edge cannot quietly return. A subprocess because the property is about a FRESH interpreter --
    in-process, some other test may already have imported routes.
    """
    import subprocess
    import sys

    probe = (
        "import sys; import skyvern.webeye.real_browser_manager; "
        "leaked = [m for m in sys.modules if m == 'skyvern.forge.sdk.routes' or m == 'agents']; "
        "sys.exit(2 if leaked else 0)"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, f"route layer leaked into the browser manager import graph\n{result.stderr[-800:]}"


def _browser_state_for_snapshot(artifacts: list[VideoArtifact]) -> MagicMock:
    browser_state = MagicMock()
    browser_state.browser_artifacts.video_artifacts = artifacts
    return browser_state


def test_snapshot_recording_prefixes_empty_when_no_artifacts() -> None:
    manager = RealBrowserManager()
    browser_state = _browser_state_for_snapshot([])
    assert manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t") == []


def test_snapshot_recording_prefixes_plans_growing_webm(tmp_path) -> None:
    """The plan captures the current on-disk length as the snapshot bound, not the live EOF."""
    manager = RealBrowserManager()
    src = tmp_path / "rec.webm"
    src.write_bytes(b"x" * 321)
    artifact = VideoArtifact(video_path=str(src), video_artifact_id="vid-0")
    browser_state = _browser_state_for_snapshot([artifact])

    plan = manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t")

    src.write_bytes(b"x" * 10_000)  # a snapshot taken now must not be enlarged by later growth
    assert plan == [RecordingPrefixSnapshot(video_artifact_id="vid-0", path=str(src), prefix_len=321)]


def test_snapshot_recording_prefixes_none_when_non_webm(tmp_path) -> None:
    manager = RealBrowserManager()
    src = tmp_path / "rec.mp4"
    src.write_bytes(b"mp4")
    artifact = VideoArtifact(video_path=str(src), video_artifact_id="vid-0")
    browser_state = _browser_state_for_snapshot([artifact])

    assert manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t") is None


def test_snapshot_recording_prefixes_none_when_missing_artifact_id(tmp_path) -> None:
    manager = RealBrowserManager()
    src = tmp_path / "rec.webm"
    src.write_bytes(b"x")
    artifact = VideoArtifact(video_path=str(src), video_artifact_id=None)
    browser_state = _browser_state_for_snapshot([artifact])

    assert manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t") is None


def test_snapshot_recording_prefixes_none_when_path_absent(tmp_path) -> None:
    manager = RealBrowserManager()
    artifact = VideoArtifact(video_path=str(tmp_path / "missing.webm"), video_artifact_id="vid-0")
    browser_state = _browser_state_for_snapshot([artifact])

    assert manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t") is None


def _owned_display_recorder_state(mp4_artifact: VideoArtifact, stopped: bool = False) -> MagicMock:
    """A browser_state whose _display_recorder is a REAL DisplayRecorder owning mp4_artifact (the strict
    producer signal snapshot_recording_prefixes uses to admit an MP4 to the bounded prefix path)."""
    from skyvern.webeye.display_recorder import DisplayRecorder

    class _P:
        returncode = None
        pid = 2_147_483_646

    rec = DisplayRecorder(display=":99", owner_id="wr_x", process=_P(), lock_fd=-1, video_artifact=mp4_artifact)
    if stopped:
        rec._stop_result = True  # is_stopped -> True (finalization case)
    browser_state = MagicMock()
    browser_state.browser_artifacts.video_artifacts = [mp4_artifact]
    browser_state.browser_artifacts._display_recorder = rec
    return browser_state


def test_snapshot_recording_prefixes_plans_owned_display_mp4(tmp_path) -> None:
    """SKY-15466: the owned, registered, growing whole-display fragmented-MP4 uses the bounded prefix path,
    snapshotting the current on-disk length (not the live EOF)."""
    manager = RealBrowserManager()
    src = tmp_path / "rec.mp4"
    src.write_bytes(b"m" * 500)
    mp4 = VideoArtifact(video_path=str(src), video_artifact_id="vid-mp4", video_file_extension="mp4")
    browser_state = _owned_display_recorder_state(mp4)

    plan = manager.snapshot_recording_prefixes(browser_state=browser_state, task_id="t")

    src.write_bytes(b"m" * 9_999)  # later growth must not enlarge the already-snapshotted bound
    assert plan == [RecordingPrefixSnapshot(video_artifact_id="vid-mp4", path=str(src), prefix_len=500)]


@pytest.mark.parametrize(
    "make_state",
    [
        lambda mp4: _browser_state_for_snapshot([mp4]),  # unowned: _display_recorder is not a DisplayRecorder
        lambda mp4: _owned_display_recorder_state(mp4, stopped=True),  # stopped: terminal byte/supersede case
    ],
    ids=["unowned_mp4", "stopped_display_mp4"],
)
def test_snapshot_recording_prefixes_none_for_non_streaming_mp4(tmp_path, make_state) -> None:
    # A bare .mp4 that is NOT an owned, live display-recorder artifact falls back to the byte path: the bounded
    # MP4 prefix path is gated on the explicit live-producer signal (owned + not stopped), not the extension.
    manager = RealBrowserManager()
    src = tmp_path / "rec.mp4"
    src.write_bytes(b"m" * 500)
    mp4 = VideoArtifact(video_path=str(src), video_artifact_id="vid-mp4", video_file_extension="mp4")
    assert manager.snapshot_recording_prefixes(browser_state=make_state(mp4), task_id="t") is None


# --- SKY-15466 whole-display recorder: cleanup must not truncate the recording, and the orphan sweep
# --- must not stop a still-live recorder on keep-open paths. ---
@pytest.mark.asyncio
async def test_cleanup_then_terminal_read_persists_finalized_mp4_bytes(tmp_path, monkeypatch) -> None:
    """Outer-contract regression: real terminal cleanup must NOT delete the finalized MP4, and the real
    terminal artifact-read consumer used by persistence (``get_video_artifacts``) must then read those
    finalized bytes into ``video_data`` — not the stale last-step snapshot. The reverted bug unlinked in
    cleanup, so the read missed the file and re-uploaded stale/empty bytes. Neither the cleanup nor the read
    is mocked."""
    from types import SimpleNamespace

    from skyvern.config import settings
    from skyvern.webeye import display_recorder
    from skyvern.webeye.browser_artifacts import BrowserArtifacts, VideoArtifact

    monkeypatch.setattr(settings, "VIDEO_PATH", str(tmp_path))
    day = tmp_path / "2026-09-03"
    day.mkdir()
    owner = "tsk_persist"
    recording = day / f"{display_recorder._safe_owner_id(owner)}.mp4"
    finalized = b"\x00\x00\x00\x18ftypisom" + b"FINALIZED-DISPLAY-MP4-BYTES" * 8
    recording.write_bytes(finalized)

    va = VideoArtifact(video_path=str(recording))
    va.video_data = b"STALE-LAST-STEP-SNAPSHOT"  # what a per-step sync left behind before finalize
    browser_state = SimpleNamespace(browser_artifacts=BrowserArtifacts(video_artifacts=[va]))

    manager = RealBrowserManager()
    # (1) real terminal cleanup for this owner (no-unlink + gated sweep) — the finalized file must survive.
    await manager.cleanup_for_task(owner, close_browser_on_completion=True)
    assert recording.exists(), "terminal cleanup must not delete the finalized recording"

    # (2) real terminal artifact read/finalize consumer used by persistence — NOT mocked.
    result = await manager.get_video_artifacts(browser_state, task_id=owner, finalize=True)
    assert len(result) == 1
    assert result[0].video_data == finalized  # byte-for-byte the finalized on-disk MP4
    assert result[0].video_data != b"STALE-LAST-STEP-SNAPSHOT"  # not the pre-finalize snapshot
    assert result[0].video_file_extension == "mp4"


def _patch_sweep(monkeypatch, swept: list[str]) -> None:
    async def _fake_sweep(owner_id: str) -> int:
        swept.append(owner_id)
        return 0

    monkeypatch.setattr(real_browser_manager, "stop_display_recorders_for_owner", _fake_sweep)


@pytest.mark.asyncio
async def test_cleanup_for_task_sweeps_recorder_only_on_terminal_close(monkeypatch) -> None:
    """Keep-open regression: the orphan sweep may run only on the actual-close path; on keep-open
    (close_browser_on_completion=False) the recorder is intentionally still live and must not be stopped."""
    swept: list[str] = []
    _patch_sweep(monkeypatch, swept)
    manager = RealBrowserManager()

    await manager.cleanup_for_task("tsk_keepopen", close_browser_on_completion=False)
    assert swept == [], "keep-open cleanup must NOT stop the live recorder"

    await manager.cleanup_for_task("tsk_close", close_browser_on_completion=True)
    assert swept == ["tsk_close"], "terminal-close cleanup should sweep exactly its own owner"


@pytest.mark.asyncio
async def test_cleanup_for_script_sweeps_recorder_only_on_effective_close(monkeypatch) -> None:
    """A session-backed script is released (not closed) so the session's browser is reused; its recorder must
    stay live/locked. The sweep gates on EFFECTIVE close (close and not browser_session_id), not raw close."""
    swept: list[str] = []
    _patch_sweep(monkeypatch, swept)
    manager = RealBrowserManager()
    monkeypatch.setattr(manager, "_drop_engine_owner", AsyncMock())

    await manager.cleanup_for_script("scr_shared", close_browser_on_completion=True, browser_session_id="pbs_x")
    assert swept == [], "a session-backed script's live recorder must not be swept"

    await manager.cleanup_for_script("scr_solo", close_browser_on_completion=True)
    assert swept == ["scr_solo"], "standalone terminal close should sweep exactly its own owner"


def _cleanup_state() -> MagicMock:
    # A browser state whose close path needs no real Playwright objects: no context/traces so tracing is
    # skipped, and close() succeeds.
    st = MagicMock()
    st.browser_context = None
    st.browser_artifacts.traces_dir = None
    st.close = AsyncMock(return_value=True)
    return st


def _install_cleanup_stubs(manager: RealBrowserManager, monkeypatch, swept: list[str], *, streams: bool) -> None:
    _patch_sweep(monkeypatch, swept)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: streams)
    monkeypatch.setattr(manager, "_stop_frame_publisher", AsyncMock())
    monkeypatch.setattr(manager, "_drop_engine_owner", AsyncMock())


# Owner-sweep contract: the orphan sweep reaps a recorder ONLY for an owner whose close was EFFECTIVE (present
# in-process, not suppressed by cross-run sharing). A shared browser is still rendering, so its recorder stays
# live/registered/locked (freeing the flock would let the next run capture it); a non-shared task/run owner IS
# reaped. Both outcomes stay distinct named rows with the exact swept set.
@pytest.mark.parametrize(
    "pages,shared_pred,run_owner,task_ids,expected_swept",
    [
        (
            ["wr_shared", "tsk_owned"],
            lambda wrid, state: wrid == "wr_shared",
            "wr_shared",
            ["tsk_owned"],
            ["tsk_owned"],
        ),
        (["wr_solo"], lambda wrid, state: False, "wr_solo", [], ["wr_solo"]),
    ],
    ids=["shared_owner_not_reaped_task_reaped", "solo_run_owner_reaped"],
)
@pytest.mark.asyncio
async def test_orphan_sweep_reaps_only_effective_close_owners(
    pages, shared_pred, run_owner, task_ids, expected_swept, monkeypatch
) -> None:
    swept: list[str] = []
    manager = RealBrowserManager()
    for p in pages:
        manager.pages[p] = _cleanup_state()
    _install_cleanup_stubs(manager, monkeypatch, swept, streams=False)
    monkeypatch.setattr(manager, "_shared_with_another_workflow_run", shared_pred)
    await manager.cleanup_for_workflow_run(run_owner, task_ids, close_browser_on_completion=True)
    assert sorted(swept) == sorted(expected_swept)  # shared owner absent; effective-close owners reaped exactly


@pytest.mark.asyncio
async def test_orphan_sweep_skips_keep_open_and_deferred_paths(monkeypatch) -> None:
    """Keep-open (close=False) and deferred (active CDP stream) paths must sweep NEITHER — the recorder is
    intentionally still live and the later real close handles release."""
    swept: list[str] = []
    manager = RealBrowserManager()
    manager.pages["wr_keep"] = _cleanup_state()
    _install_cleanup_stubs(manager, monkeypatch, swept, streams=False)
    monkeypatch.setattr(manager, "_shared_with_another_workflow_run", lambda wrid, state: False)
    await manager.cleanup_for_workflow_run("wr_keep", ["tsk_k"], close_browser_on_completion=False)
    assert swept == []

    swept.clear()
    manager2 = RealBrowserManager()
    manager2.pages["wr_defer"] = _cleanup_state()
    _install_cleanup_stubs(manager2, monkeypatch, swept, streams=True)
    monkeypatch.setattr(manager2, "_shared_with_another_workflow_run", lambda wrid, state: False)
    # Keep the deferred branch actually deferred: set_deferred_close_params must report streams still active.
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.set_deferred_close_params", lambda *a, **k: True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.persist_session_cookies", AsyncMock())
    monkeypatch.setattr(manager2, "_finalize_deferred_display_recording", AsyncMock())
    await manager2.cleanup_for_workflow_run("wr_defer", ["tsk_d"], close_browser_on_completion=True)
    assert swept == []


@pytest.mark.asyncio
async def test_workflow_sweep_cancel_still_sweeps_siblings_releases_session_and_completes_teardown(monkeypatch) -> None:
    # A second cancel landing mid-sweep must not abandon sibling owners' recorders (leaking bridge/flock) nor skip
    # the run's session release + stream teardown: latch it, finish every owner + terminal work once, then re-raise.
    swept: list[str] = []

    async def _sweep(owner_id: str) -> int:
        swept.append(owner_id)
        if len(swept) == 1:  # first owner finishes (appended) THEN the caller's cancel is delivered
            raise asyncio.CancelledError()
        return 0

    manager = RealBrowserManager()
    manager.pages["wr_run"] = _cleanup_state()
    manager.pages["tsk_owned"] = _cleanup_state()
    _install_cleanup_stubs(manager, monkeypatch, swept, streams=False)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stop_display_recorders_for_owner", _sweep)
    monkeypatch.setattr(manager, "_shared_with_another_workflow_run", lambda wrid, state: False)
    release = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_release_persistent_session", release)
    teardown = MagicMock()
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.complete_stream_teardown", teardown)

    with pytest.raises(asyncio.CancelledError):
        await manager.cleanup_for_workflow_run(
            "wr_run", ["tsk_owned"], close_browser_on_completion=True, browser_session_id="pbs_x", organization_id="o"
        )

    assert sorted(swept) == ["tsk_owned", "wr_run"]  # sibling still swept despite the first owner's mid-sweep cancel
    release.assert_awaited_once()  # session release ran once
    teardown.assert_called_once_with("wr_run")  # stream teardown completed once


@pytest.mark.parametrize("run_state_present", [True, False], ids=["run-browser-deferred", "task-browser-only"])
@pytest.mark.asyncio
async def test_workflow_run_cleanup_clears_run_dialog_answers_even_when_the_browser_survives(
    monkeypatch: pytest.MonkeyPatch, run_state_present: bool
) -> None:
    manager = RealBrowserManager()
    browser_state = MagicMock()
    browser_state.browser_artifacts.traces_dir = None
    browser_state.browser_artifacts.browser_session_dir = "/tmp/fake_profile"
    browser_state.close = AsyncMock()
    if run_state_present:
        manager.pages["wr_dialog_run"] = browser_state
    manager.pages["tsk_dialog_run"] = browser_state
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.persist_session_cookies", AsyncMock())
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: True)
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.set_deferred_close_params", MagicMock(return_value=True))
    context = MagicMock()
    for run_id in ("wr_dialog_run", "wr_dialog_child", "wr_dialog_other"):
        dialog_handler.set_run_dialog_policy(context, "accept", None, run_id)

    try:
        await manager.cleanup_for_workflow_run(
            "wr_dialog_run",
            task_ids=["tsk_dialog_run"],
            close_browser_on_completion=False,
            child_workflow_run_ids=["wr_dialog_child"],
        )
        remaining = list(dialog_handler._run_dialog_policies[context])
    finally:
        dialog_handler.clear_run_dialog_policies(["wr_dialog_other"])

    browser_state.close.assert_not_awaited()
    assert remaining == ["wr_dialog_other"]


@pytest.mark.parametrize("shared", [False, True], ids=["unshared", "shared-with-another-run"])
@pytest.mark.asyncio
async def test_workflow_run_cleanup_drops_unnamed_run_answers_only_from_an_unshared_context(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    manager = RealBrowserManager()
    context = MagicMock()
    browser_state = MagicMock()
    browser_state.browser_context = context
    browser_state.browser_artifacts.traces_dir = None
    browser_state.close = AsyncMock()
    manager.pages["wr_dialog_top"] = browser_state
    monkeypatch.setattr("skyvern.webeye.real_browser_manager.stream_ref_active", lambda wrid: False)
    monkeypatch.setattr(manager, "_shared_with_another_workflow_run", lambda *_args: shared)
    dialog_handler.set_run_dialog_policy(context, "accept", None, "wr_dialog_grandchild")

    try:
        await manager.cleanup_for_workflow_run("wr_dialog_top", task_ids=[], close_browser_on_completion=False)
        remaining = list(dialog_handler._run_dialog_policies.get(context, {}))
    finally:
        dialog_handler.clear_run_dialog_policies(["wr_dialog_grandchild"])

    assert remaining == (["wr_dialog_grandchild"] if shared else [])


@pytest.mark.asyncio
async def test_a_run_occupying_a_persistent_session_drops_a_previous_runs_dialog_answer() -> None:
    manager = RealBrowserManager()
    context = MagicMock()
    pbs_state = MagicMock()
    pbs_state.browser_context = context
    pbs_state.get_working_page = AsyncMock(return_value=MagicMock())
    pbs_state.get_or_create_page = AsyncMock()
    answers_at_navigation: list[list[str]] = []
    pbs_state.navigate_to_url = AsyncMock(
        side_effect=lambda **_kwargs: answers_at_navigation.append(
            list(dialog_handler._run_dialog_policies.get(context, {}))
        )
    )
    dialog_handler.set_run_dialog_policy(context, "dismiss", None, "wr_dialog_previous")

    try:
        with patch_browser_manager_app() as mock_app:
            configure_browser_context_acquired_hook(mock_app)
            mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(return_value=pbs_state)
            mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()
            await manager.get_or_create_for_workflow_run(
                workflow_run=make_workflow_run("wr_dialog_next"),
                url="https://example.com",
                browser_session_id="bs_dialog",
            )
        remaining = list(dialog_handler._run_dialog_policies.get(context, {}))
    finally:
        dialog_handler.clear_run_dialog_policies(["wr_dialog_previous"])

    assert answers_at_navigation == [[]]
    assert remaining == []


@pytest.mark.asyncio
async def test_a_child_run_inheriting_its_parents_browser_keeps_the_parents_dialog_answer() -> None:
    manager = RealBrowserManager()
    context = MagicMock()
    parent_state = MagicMock()
    parent_state.browser_context = context
    parent_state.get_working_page = AsyncMock(return_value=MagicMock())
    manager.pages["wr_dialog_parent"] = parent_state
    dialog_handler.set_run_dialog_policy(context, "dismiss", None, "wr_dialog_unrelated")
    dialog_handler.set_run_dialog_policy(context, "accept", None, "wr_dialog_parent")

    try:
        with patch_browser_manager_app() as mock_app:
            configure_browser_context_acquired_hook(mock_app)
            with patch.object(manager, "_start_frame_publisher", AsyncMock()):
                result = await manager.get_or_create_for_workflow_run(
                    workflow_run=make_workflow_run("wr_dialog_child", parent_workflow_run_id="wr_dialog_parent"),
                    url="https://example.com",
                )
        remaining = list(dialog_handler._run_dialog_policies.get(context, {}))
    finally:
        dialog_handler.clear_run_dialog_policies(["wr_dialog_parent", "wr_dialog_unrelated"])

    assert result is parent_state
    assert remaining == ["wr_dialog_parent"]


@pytest.mark.asyncio
async def test_a_nested_run_keeps_every_live_ancestors_dialog_answer() -> None:
    """Runs A -> B -> C -> D on one browser: D's acquisition must not drop B, which it cannot name."""
    manager = RealBrowserManager()
    context = MagicMock()
    shared_state = MagicMock()
    shared_state.browser_context = context
    shared_state.get_working_page = AsyncMock(return_value=MagicMock())
    live = {"wr_dialog_a", "wr_dialog_b", "wr_dialog_c"}
    # wr_dialog_gone finished but left its page entry behind, so liveness decides, not the entry.
    for run_id in (*live, "wr_dialog_gone"):
        manager.pages[run_id] = shared_state
    for run_id in ("wr_dialog_b", "wr_dialog_gone"):
        dialog_handler.set_run_dialog_policy(context, "accept", None, run_id)

    try:
        with patch_browser_manager_app() as mock_app:
            configure_browser_context_acquired_hook(mock_app)
            mock_app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context = lambda run_id: run_id in live
            with patch.object(manager, "_start_frame_publisher", AsyncMock()):
                await manager.get_or_create_for_workflow_run(
                    workflow_run=make_workflow_run("wr_dialog_d", parent_workflow_run_id="wr_dialog_c"),
                    url="https://example.com",
                )
        remaining = list(dialog_handler._run_dialog_policies.get(context, {}))
    finally:
        dialog_handler.clear_run_dialog_policies(["wr_dialog_b", "wr_dialog_gone"])

    assert remaining == ["wr_dialog_b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_address", [None, ""])
async def test_first_try_fields_ride_on_a_clean_create_acquire_result(browser_address: str | None) -> None:
    # Real dispatch: the first-try enrichment must appear on the canonical acquire_result event for
    # a create, computed from the (empty) sample — no retries, no fallback => first_try_success true.
    # An empty address launches a browser like an absent one, so it is a create too.
    manager = RealBrowserManager()
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        await manager._create_browser_state(workflow_run_id="wf-clean", browser_address=browser_address)
    events = [e for e in logs if e.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["acquire_mode"] == "create"
    assert events[0]["outcome"] == "success"
    assert events[0]["first_try_success"] is True
    assert events[0]["provider_create_retry_count"] == 0
    assert events[0]["cdp_connect_retry_count"] == 0
    assert events[0]["fallback_target"] == "none"


@pytest.mark.asyncio
async def test_engine_boot_fallback_is_one_event_and_not_first_try() -> None:
    # F3: a Rustwright boot failure that degrades once to the classical engine is ONE acquisition
    # that needed an application-level retry — exactly one acquire_result, first_try_success false,
    # never a +2 denominator / +1 numerator.
    manager = RealBrowserManager()
    failure = RuntimeError("driver unavailable")
    fallback = _engine_sel("playwright")
    selection = _engine_sel("rustwright", boot_fallback=fallback, start=AsyncMock(side_effect=failure))
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        await manager._create_browser_state(workflow_run_id="wf-boot")
    events = [e for e in logs if e.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["outcome"] == "success"
    assert events[0]["first_try_success"] is False
    assert events[0]["fallback_target"] == "classical_engine"


@pytest.mark.asyncio
async def test_attach_acquire_result_has_no_first_try_fields() -> None:
    # F2: attach is not a session-creation attempt and must not enter the create denominator —
    # no first-try enrichment on its acquire_result.
    manager = RealBrowserManager()
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        await manager._create_browser_state(workflow_run_id="wf-attach", browser_address="ws://existing:9222")
    events = [e for e in logs if e.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["acquire_mode"] == "attach"
    assert "first_try_success" not in events[0]
    assert "provider_create_retry_count" not in events[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("create failed before a session id"), asyncio.CancelledError()])
async def test_first_try_fields_present_on_failure_and_cancellation(failure: BaseException) -> None:
    # M1: the first-try enrichment must ride the FAILURE/cancellation acquire_result too (reordering
    # the scope vs failure-emit context managers would silently strip fields from failure events and
    # bias a presence-denominated ratio upward). Fields present, first_try_success false, scope reset.
    from skyvern.webeye.browser_acquisition_sample import current_browser_acquisition_sample

    manager = RealBrowserManager()
    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(side_effect=failure),
        ),
        capture_logs() as logs,
    ):
        with pytest.raises(type(failure)):
            await manager._create_browser_state(workflow_run_id="wf-fail")
    events = [e for e in logs if e.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1
    assert events[0]["acquire_mode"] == "create"
    assert events[0]["outcome"] == "failure"
    assert events[0]["first_try_success"] is False
    assert events[0]["provider_create_retry_count"] == 0
    assert events[0]["cdp_connect_retry_count"] == 0
    assert events[0]["fallback_target"] == "none"
    # The sample scope is always reset once the acquisition boundary unwinds.
    assert current_browser_acquisition_sample() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [False, True])
async def test_vendor_create_with_address_resolves_acquire_result_to_create(failing: bool) -> None:
    # A browser_address is supplied (pre-dispatch heuristic reads attach), but a vendor branch marks
    # the acquisition create at dispatch time — the REAL dispatch note is exercised in the cloud
    # runtime-classifier tests; here the mocked creator stands in for that note to prove the
    # boundary threads it. Both the success and the terminal failure canonical acquire_result must
    # resolve to acquire_mode=create and carry first-try fields, so vendor creates with a fallback
    # address are not undercounted on either outcome.
    from skyvern.webeye.browser_acquisition_sample import note_resolved_acquire_mode

    manager = RealBrowserManager()

    async def dispatch(*args: object, **kwargs: object) -> tuple[object, BrowserArtifacts, None]:
        note_resolved_acquire_mode("create")  # what the real vendor dispatch does before its attempt
        if failing:
            raise RuntimeError("vendor create failed before a session id")
        return (MagicMock(), BrowserArtifacts(), None)

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=dispatch)
        ),
        capture_logs() as logs,
    ):
        if failing:
            with pytest.raises(RuntimeError):
                await manager._create_browser_state(
                    workflow_run_id="wf-vendor", browser_address="ws://rotation-addr:9222"
                )
        else:
            await manager._create_browser_state(workflow_run_id="wf-vendor", browser_address="ws://rotation-addr:9222")
    events = [e for e in logs if e.get("browser_runtime_event") == "acquire_result"]
    assert len(events) == 1  # single terminal event
    assert events[0]["acquire_mode"] == "create"  # resolved from the dispatch note, not the address heuristic
    assert "first_try_success" in events[0]
    assert events[0]["outcome"] == ("failure" if failing else "success")
    assert events[0]["first_try_success"] is (False if failing else True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recorded", "session_id", "runtime", "vendor"),
    [
        (None, None, "local", None),
        (None, "pbs_owner", "pbs", None),
        (("vendor", "vendor-a"), None, "vendor", "vendor-a"),
        (("pbs", "vendor-b"), "pbs_owner", "pbs", "vendor-b"),
    ],
)
@pytest.mark.parametrize("failing", [False, True])
async def test_every_runtime_event_of_a_browser_carries_its_acquired_runtime(
    recorded: tuple[str, str] | None, session_id: str | None, runtime: str, vendor: str | None, failing: bool
) -> None:
    manager = RealBrowserManager()

    async def dispatch(*args: object, **kwargs: object) -> tuple[object, BrowserArtifacts, None]:
        if recorded is not None:
            note_browser_runtime(*recorded)  # what a cloud creator records on entry
        if failing:
            raise RuntimeError("creation failed after dispatch")
        return (MagicMock(), BrowserArtifacts(), None)

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=dispatch)
        ),
        capture_logs() as logs,
    ):
        if failing:
            with pytest.raises(RuntimeError):
                await manager._create_browser_state(workflow_run_id="wr_owner", browser_session_id=session_id)
        else:
            state = await manager._create_browser_state(workflow_run_id="wr_owner", browser_session_id=session_id)
            state.bind_runtime_event_context(BrowserRuntimeLogContext.for_run(workflow_run_id="wr_next"))
            state.record_browser_acquisition("reuse")
            with (
                patch.object(state, "get_working_page", AsyncMock(return_value=MagicMock())),
                patch.object(SkyvernFrame, "_take_scrolling_screenshot", AsyncMock(side_effect=TimeoutError())),
            ):
                with pytest.raises(TimeoutError):
                    await state.take_post_action_screenshot(scrolling_number=0)
                with pytest.raises(TimeoutError):
                    await state.take_fullpage_screenshot()
    events = [entry for entry in logs if entry.get("browser_runtime_event")]
    assert [(entry["browser_runtime_event"], entry.get("outcome")) for entry in events] == (
        [("acquire_result", "failure")]
        if failing
        else [
            ("acquire_result", "success"),
            ("acquire_result", "success"),
            ("screenshot_failure", "timeout"),
            ("screenshot_failure", "timeout"),
        ]
    )
    assert all((entry["browser_runtime"], entry.get("browser_vendor")) == (runtime, vendor) for entry in events)
    assert all(entry["browser_engine"] == "playwright" for entry in events)


@pytest.mark.asyncio
async def test_a_browser_replaced_mid_run_reports_the_runtime_of_its_replacement() -> None:
    manager = RealBrowserManager()
    creators = [("vendor", "vendor-a"), ("local", None)]

    async def dispatch(*args: object, **kwargs: object) -> tuple[object, BrowserArtifacts, None]:
        note_browser_runtime(*creators.pop(0))
        return (MagicMock(), BrowserArtifacts(), None)

    with (
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=_engine_sel("playwright"))),
        patch.object(
            real_browser_manager.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=dispatch)
        ),
        patch.object(
            real_browser_state_module.BrowserContextFactory, "create_browser_context", AsyncMock(side_effect=dispatch)
        ),
        capture_logs() as logs,
    ):
        state = await manager._create_browser_state(workflow_run_id="wr_owner")
        # The vendor browser is lost mid-run; the replacement degrades to a local launch.
        state.browser_context = None
        with (
            patch.object(state, "get_working_page", AsyncMock(return_value=MagicMock())),
            patch.object(SkyvernFrame, "_take_scrolling_screenshot", AsyncMock(side_effect=TimeoutError())),
        ):
            await state.check_and_fix_state()
            with pytest.raises(TimeoutError):
                await state.take_post_action_screenshot(scrolling_number=0)
    [failure] = [entry for entry in logs if entry.get("browser_runtime_event") == "screenshot_failure"]
    assert (failure["browser_runtime"], failure.get("browser_vendor")) == ("local", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "browser_session_id",
        "created_for_workflow_run_id",
        "bound_key",
        "browser_address",
        "inherited",
        "expected_source",
    ),
    [
        ("pbs_caller", None, None, None, False, BrowserSettingsSource.existing_session),
        ("pbs_other_run", "wr_other", None, None, False, BrowserSettingsSource.existing_session),
        ("pbs_other_key", None, "tz:sha256:other", None, False, BrowserSettingsSource.existing_session),
        (None, None, None, "http://127.0.0.1:9222", False, BrowserSettingsSource.existing_session),
        (None, None, None, None, True, BrowserSettingsSource.existing_session),
        ("pbs_own", "wr_tz", None, None, False, BrowserSettingsSource.workflow_version),
        ("pbs_reused", "wr_first", "tz:sha256:run", None, False, BrowserSettingsSource.workflow_version),
        (None, None, None, None, False, BrowserSettingsSource.workflow_version),
    ],
    ids=[
        "caller-session",
        "other-runs-session",
        "bound-to-another-key",
        "browser-address",
        "parent-inherited",
        "own-session",
        "reused-same-version-and-timezone",
        "own-launch",
    ],
)
async def test_run_timezone_receipt_claims_the_workflow_version_only_for_a_browser_launched_for_it(
    browser_session_id: str | None,
    created_for_workflow_run_id: str | None,
    bound_key: str | None,
    browser_address: str | None,
    inherited: bool,
    expected_source: BrowserSettingsSource,
) -> None:
    zone = "America/New_York"
    run = make_workflow_run("wr_tz")
    run.browser_settings = BrowserSettings(timezone_id=zone)
    run.browser_address = browser_address
    run.workflow_permanent_id = "wpid_tz"
    run.reuse_bound_key = "tz:sha256:run"
    state = MagicMock()
    state.get_working_page = AsyncMock(return_value=_page_reporting(zone, zone))
    session = SimpleNamespace(
        browser_settings=BrowserSettings(timezone_id=zone),
        created_for_workflow_run_id=created_for_workflow_run_id,
        bound_workflow_permanent_id="wpid_tz" if bound_key else None,
        bound_key=bound_key,
    )
    with patch_browser_manager_app() as mock_app:
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_session = AsyncMock(return_value=session)
        record = mock_app.DATABASE.workflow_runs.record_workflow_run_browser_settings_receipt = AsyncMock()
        await real_browser_manager._record_run_timezone_receipt(
            run, state, browser_session_id=browser_session_id, inherited=inherited
        )

    assert record.await_args.args == ("wr_tz", run.organization_id, build_timezone_receipt(zone, zone, expected_source))


def _page_reporting(reported: object, browser_name_for_requested: object) -> MagicMock:
    """A page whose isolated-world probe returns these values."""
    cdp_session = MagicMock()
    cdp_session.send = AsyncMock(
        side_effect=[
            {"frameTree": {"frame": {"id": "frame-1"}}},
            {"executionContextId": 7},
            {"result": {"value": [reported, browser_name_for_requested]}},
        ]
    )
    cdp_session.detach = AsyncMock()
    page = MagicMock()
    page.context.new_cdp_session = AsyncMock(return_value=cdp_session)
    return page


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "reported", "browser_name_for_requested", "expected_status"),
    [
        ("Asia/Kolkata", "Asia/Calcutta", "Asia/Calcutta", "verified"),
        ("Europe/Kyiv", "Europe/Kiev", "Europe/Kiev", "verified"),
        ("America/New_York", "America/Toronto", "America/New_York", "mismatch"),
        ("Asia/Kolkata", "Etc/Unknown", "Asia/Calcutta", "unknown"),
    ],
    ids=["alias-kolkata", "alias-kyiv", "same-offset-other-zone", "not-a-zone"],
)
async def test_the_receipt_accepts_the_browser_name_for_the_requested_zone_and_nothing_else(
    requested: str, reported: str, browser_name_for_requested: str, expected_status: str
) -> None:
    receipt = await browser_settings_receipts.measure_timezone_receipt(
        _page_reporting(reported, browser_name_for_requested), requested, BrowserSettingsSource.workflow_version
    )

    assert receipt.status == expected_status


@pytest.mark.asyncio
async def test_persistent_session_lost_mid_run_is_not_reconnected_for_that_run() -> None:
    manager = RealBrowserManager()
    state = lost_browser_state("wfr_pbs")
    manager.pages["wfr_pbs"] = state

    with (
        patch.object(manager, "_create_browser_state", new=AsyncMock()) as mock_create,
        pytest.raises(MissingBrowserState) as exc_info,
    ):
        await manager.get_or_create_for_workflow_run(
            workflow_run=make_workflow_run("wfr_pbs"), url=None, browser_session_id="pbs_1"
        )

    assert BROWSER_CONNECTION_LOST_ERROR_CODE in str(exc_info.value)
    mock_create.assert_not_awaited()
    assert manager.pages["wfr_pbs"] is state


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["before_inheritance", "during_the_liveness_probe", "probe_failure_only"])
async def test_child_run_does_not_get_a_fresh_browser_after_the_parent_lost_its_browser(loss: str) -> None:
    manager = RealBrowserManager()
    parent_state, context = run_bound_browser_state("wfr_parent")
    context._impl_obj = SimpleNamespace(_closed=False, _close_was_called=False, _connection=None)
    context.browser.is_connected.return_value = True

    def probe() -> None:
        if loss == "during_the_liveness_probe":
            parent_state._on_browser_context_closed(context)
        raise TargetClosedError("Target page, context or browser has been closed")

    context.cookies = AsyncMock(side_effect=probe)
    if loss == "before_inheritance":
        parent_state._on_browser_context_closed(context)
    manager.pages["wfr_parent"] = parent_state
    fresh_state = MagicMock()
    fresh_state.get_or_create_page = AsyncMock()

    with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as mock_create:
        acquire = manager.get_or_create_for_workflow_run(
            workflow_run=make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent"),
            url="https://example.com",
            browser_session_id=None,
        )
        if loss == "probe_failure_only":
            assert await acquire is fresh_state
            assert manager.pages["wfr_parent"] is fresh_state
            return
        with pytest.raises(MissingBrowserState, match=BROWSER_CONNECTION_LOST_ERROR_CODE):
            await acquire

    assert context.cookies.await_count == (0 if loss == "before_inheritance" else 1)
    mock_create.assert_not_awaited()
    assert manager.pages["wfr_parent"] is parent_state
    assert parent_state.get_browser_connection_loss() is not None
    assert "wfr_child" not in manager.pages


@pytest.mark.asyncio
@pytest.mark.parametrize("seam", ["frame_publisher", "timezone_receipt", "acquisition_hook", None])
async def test_child_does_not_take_over_a_parent_browser_lost_during_the_handoff(seam: str | None) -> None:
    manager = RealBrowserManager()
    parent_state, context = run_bound_browser_state("wfr_parent")
    parent_state.get_working_page = AsyncMock(return_value=MagicMock())
    manager.pages["wfr_parent"] = parent_state

    def lose_at(name: str) -> None:
        if seam == name:
            parent_state._on_browser_context_closed(context)

    with (
        patch.object(manager, "_start_frame_publisher", AsyncMock(side_effect=lambda **_: lose_at("frame_publisher"))),
        patch.object(
            real_browser_manager,
            "_record_run_timezone_receipt",
            AsyncMock(side_effect=lambda *_, **__: lose_at("timezone_receipt")),
        ),
        patch.object(
            real_browser_manager.app.AGENT_FUNCTION,
            "on_browser_context_acquired",
            AsyncMock(side_effect=lambda *_: lose_at("acquisition_hook")),
        ),
        patch.object(manager, "_create_browser_state", new=AsyncMock()) as mock_create,
        pytest.raises(MissingBrowserState, match=BROWSER_CONNECTION_LOST_ERROR_CODE) if seam else nullcontext(),
    ):
        await manager.get_or_create_for_workflow_run(
            workflow_run=make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent"), browser_session_id=None
        )

    mock_create.assert_not_awaited()
    assert manager.pages["wfr_parent"] is parent_state
    assert manager.pages.get("wfr_child") is (None if seam else parent_state)
    assert parent_state.runtime_event_context.workflow_run_id == ("wfr_parent" if seam else "wfr_child")
    assert (parent_state.get_browser_connection_loss() is not None) == bool(seam)


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_to", ["finished_child_lost", "finished_child_healthy", "own_run_lost"])
async def test_run_does_not_take_over_a_shared_browser_its_finished_child_lost(bound_to: str) -> None:
    manager = RealBrowserManager()
    owner = "wfr_parent" if bound_to == "own_run_lost" else "wfr_child"
    state, context = run_bound_browser_state(owner)
    if bound_to != "finished_child_healthy":
        state._on_browser_context_closed(context)
    # A finished child that shared the parent's browser leaves it bound to itself; only the parent key remains.
    manager.pages["wfr_parent"] = state

    with (
        patch.object(manager, "_create_browser_state", new=AsyncMock()) as mock_create,
        pytest.raises(MissingBrowserState, match=BROWSER_CONNECTION_LOST_ERROR_CODE)
        if bound_to == "finished_child_lost"
        else nullcontext(),
    ):
        assert await manager.get_or_create_for_workflow_run(make_workflow_run("wfr_parent")) is state

    mock_create.assert_not_awaited()
    assert manager.pages == {"wfr_parent": state}
    assert state.runtime_event_context.workflow_run_id == (
        "wfr_child" if bound_to == "finished_child_lost" else "wfr_parent"
    )
    assert (state.get_browser_connection_loss() is not None) == (bound_to != "finished_child_healthy")


@pytest.mark.asyncio
async def test_released_owners_loss_does_not_refuse_an_independent_later_owner() -> None:
    manager = RealBrowserManager()
    state = lost_browser_state("wfr_earlier")
    state.mark_run_released()
    manager.pages["wfr_later"] = state

    assert (
        await manager.get_or_create_for_workflow_run(make_workflow_run("wfr_later"), browser_session_id=None) is state
    )
    assert state.runtime_event_context.workflow_run_id == "wfr_later"
    assert state.get_browser_connection_loss() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [False, True])
async def test_parent_keyed_loss_only_blocks_an_active_owner(released: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forge_app.AGENT_FUNCTION, "on_browser_run_released", MagicMock())
    manager = RealBrowserManager()
    state = lost_browser_state("wfr_sibling")
    if released:
        state.mark_run_released()
    manager.pages["wfr_parent"] = state
    fresh_state, _ = run_bound_browser_state("wfr_child")
    fresh_state.get_or_create_page = AsyncMock()
    state.get_or_create_page = AsyncMock(side_effect=AssertionError("stale browser must not be reconnected"))

    with patch.object(manager, "_create_browser_state", new=AsyncMock(return_value=fresh_state)) as create:
        acquire = manager.get_or_create_for_workflow_run(
            make_workflow_run("wfr_child", parent_workflow_run_id="wfr_parent")
        )
        if released:
            assert await acquire is fresh_state
            assert manager.pages["wfr_parent"] is fresh_state
            assert manager.pages["wfr_child"] is fresh_state
            create.assert_awaited_once()
        else:
            with pytest.raises(MissingBrowserState, match=BROWSER_CONNECTION_LOST_ERROR_CODE):
                await acquire
            assert manager.pages == {"wfr_parent": state}
            create.assert_not_awaited()
    state.get_or_create_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_pbs_navigation_runs_before_navigation_before_each_goto_including_the_reconnect() -> None:
    from skyvern.exceptions import FailedToNavigateToUrl

    order: list[tuple[str, object]] = []
    stale = _stale_pbs_browser_state(
        navigate_exc=FailedToNavigateToUrl(
            url="https://example.com",
            error_message="Page.goto: Connection closed while reading from the driver",
        )
    )
    fresh = _fresh_pbs_browser_state()

    async def stale_goto(**_kwargs: object) -> None:
        order.append(("goto", stale))
        raise FailedToNavigateToUrl(
            url="https://example.com", error_message="Page.goto: Connection closed while reading from the driver"
        )

    async def fresh_goto(**_kwargs: object) -> None:
        order.append(("goto", fresh))

    stale.navigate_to_url = AsyncMock(side_effect=stale_goto)
    fresh.navigate_to_url = AsyncMock(side_effect=fresh_goto)
    workflow_run = make_workflow_run("wfr_pbs_hook")

    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        mock_app.PERSISTENT_SESSIONS_MANAGER.get_browser_state = AsyncMock(side_effect=[stale, fresh])
        mock_app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state = AsyncMock()
        mock_app.PERSISTENT_SESSIONS_MANAGER.set_browser_state = AsyncMock()

        result = await RealBrowserManager().get_or_create_for_workflow_run(
            workflow_run=workflow_run,
            url="https://example.com",
            browser_session_id="pbs_hook",
            before_navigation=lambda state: order.append(("hook", state)),
        )

    assert result is fresh
    assert order == [("hook", stale), ("goto", stale), ("hook", fresh), ("goto", fresh)]


@pytest.fixture
def tracked_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_liveness, "_enabled", True)
    monkeypatch.setattr(run_liveness, "_registry", {})


def _owned_browser_state() -> MagicMock:
    state = MagicMock()
    state.browser_artifacts.traces_dir = None
    state.close = AsyncMock(return_value=True)
    state.detach_remote_driver = AsyncMock()
    state.get_or_create_page = AsyncMock()
    state.is_connected = MagicMock(return_value=True)
    return state


def _patch_forge_app(monkeypatch: pytest.MonkeyPatch, manager: RealBrowserManager, sessions: Any) -> MagicMock:
    import skyvern.forge as forge_module

    fake_app = MagicMock(BROWSER_MANAGER=manager, PERSISTENT_SESSIONS_MANAGER=sessions)
    fake_app.AGENT_FUNCTION.enforce_workflow_run_credential_use = AsyncMock()
    fake_app.AGENT_FUNCTION.enforce_browser_session_credential_use = AsyncMock()
    configure_browser_context_acquired_hook(fake_app)
    monkeypatch.setattr(forge_module, "app", fake_app)
    monkeypatch.setattr(real_browser_manager, "app", fake_app)
    monkeypatch.setattr(real_browser_manager, "persist_session_cookies", AsyncMock())
    return fake_app


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_deferred_close_leaves_the_browser_to_its_live_adopter_after_a_replacing_attempt_departs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A defers its browser for an attached stream; attempt 2 adopts it; attempt 3 replaces that registration and
    # leaves. Attempt 2 still runs and is the browser's recorded owner, so the drain must not close it.
    workflow_run_id = "wfr_recorded_adopter"
    manager = RealBrowserManager()
    browser = _owned_browser_state()
    _patch_forge_app(monkeypatch, manager, MagicMock())
    assert registries.try_stream_ref_inc(workflow_run_id) is True
    deferred, a_exit, adopted, b_cleanup = (asyncio.Event() for _ in range(4))

    async def first_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            assert manager._publish_run_browser(workflow_run_id, browser, exclusive=True)
            await manager.cleanup_for_workflow_run(workflow_run_id, task_ids=[], close_browser_on_completion=True)
            deferred.set()
            await a_exit.wait()

    async def adopting_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
            assert manager.get_for_workflow_run(workflow_run_id) is browser
            adopted.set()
            await b_cleanup.wait()
            await manager.cleanup_for_workflow_run(workflow_run_id, task_ids=[], close_browser_on_completion=True)

    first = asyncio.create_task(first_attempt())
    await deferred.wait()
    adopter = asyncio.create_task(adopting_attempt())
    await adopted.wait()
    with run_liveness.track_run(workflow_run_id, "workflow_run", 3):
        pass
    a_exit.set()
    await first

    await registries.stream_ref_dec(workflow_run_id)

    browser.close.assert_not_awaited()
    assert manager.pages.get(workflow_run_id) is browser

    b_cleanup.set()
    await adopter

    browser.close.assert_awaited_once()
    assert workflow_run_id not in manager.pages


def _session_cache() -> DefaultPersistentSessionsManager:
    sessions = object.__new__(DefaultPersistentSessionsManager)
    sessions._browser_sessions = {}
    sessions.get_browser_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
    sessions.get_session = AsyncMock(return_value=None)  # type: ignore[method-assign]
    sessions.begin_session = AsyncMock()  # type: ignore[attr-defined]
    return sessions


async def _resume_after_successor_caches(
    monkeypatch: pytest.MonkeyPatch, acquire: Any, workflow_run_id: str, session_id: str
) -> tuple[DefaultPersistentSessionsManager, RealBrowserManager, MagicMock, MagicMock]:
    """The first attempt is creating its session browser when a successor attempt caches and publishes its own."""
    manager = RealBrowserManager()
    sessions = _session_cache()
    _patch_forge_app(monkeypatch, manager, sessions)
    stale, successor = _owned_browser_state(), _owned_browser_state()
    successor_ready, successor_exit = asyncio.Event(), asyncio.Event()

    async def successor_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
            await sessions.set_browser_state(session_id, successor, "org_test")
            assert manager._publish_run_browser(workflow_run_id, successor, exclusive=False)
            successor_ready.set()
            await successor_exit.wait()

    async def create_while_superseded(**_: Any) -> MagicMock:
        asyncio.create_task(successor_attempt())
        await successor_ready.wait()
        return stale

    monkeypatch.setattr(manager, "_create_browser_state", create_while_superseded)
    try:
        with (
            run_liveness.track_run(workflow_run_id, "workflow_run", 1),
            pytest.raises(WorkflowAttemptDispatchSuperseded),
        ):
            await acquire(manager)
    finally:
        successor_exit.set()
    return sessions, manager, stale, successor


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_superseded_workflow_acquisition_keeps_the_successors_cached_session_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_run = make_workflow_run("wfr_session_cache")

    async def acquire(manager: RealBrowserManager) -> None:
        await manager.get_or_create_for_workflow_run(
            workflow_run=workflow_run, url="https://example.com", browser_session_id="pbs_cache"
        )

    sessions, manager, stale, successor = await _resume_after_successor_caches(
        monkeypatch, acquire, "wfr_session_cache", "pbs_cache"
    )

    cached = sessions._browser_sessions["pbs_cache"]
    assert cached.browser_state is successor
    assert not cached.retirement.started.is_set()
    assert manager.pages["wfr_session_cache"] is successor
    stale.detach_remote_driver.assert_awaited_once()
    stale.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_superseded_task_acquisition_keeps_the_successors_cached_session_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = make_task("tsk_session_cache", workflow_run_id="wfr_task_session_cache")

    async def acquire(manager: RealBrowserManager) -> None:
        await manager.get_or_create_for_task(task=task, browser_session_id="pbs_task_cache")

    sessions, manager, stale, successor = await _resume_after_successor_caches(
        monkeypatch, acquire, "wfr_task_session_cache", "pbs_task_cache"
    )

    cached = sessions._browser_sessions["pbs_task_cache"]
    assert cached.browser_state is successor
    assert not cached.retirement.started.is_set()
    assert manager.pages["wfr_task_session_cache"] is successor
    stale.detach_remote_driver.assert_awaited_once()
    stale.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_cancelled_superseded_acquisition_still_finishes_detaching_its_local_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing else owns the refused, never-published wrapper, so a cancel must not cut its local detach short.
    workflow_run_id, session_id = "wfr_cancelled_detach", "pbs_cancelled_detach"
    manager = RealBrowserManager()
    sessions = _session_cache()
    _patch_forge_app(monkeypatch, manager, sessions)
    stale, successor = _owned_browser_state(), _owned_browser_state()
    detaching, release_detach, successor_ready, successor_exit = (asyncio.Event() for _ in range(4))
    detached: list[bool] = []

    async def slow_detach() -> None:
        detaching.set()
        await release_detach.wait()
        detached.append(True)

    stale.detach_remote_driver = AsyncMock(side_effect=slow_detach)

    async def successor_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
            await sessions.set_browser_state(session_id, successor, "org_test")
            assert manager._publish_run_browser(workflow_run_id, successor, exclusive=False)
            successor_ready.set()
            await successor_exit.wait()

    async def create_while_superseded(**_: Any) -> MagicMock:
        asyncio.create_task(successor_attempt())
        await successor_ready.wait()
        return stale

    monkeypatch.setattr(manager, "_create_browser_state", create_while_superseded)
    workflow_run = make_workflow_run(workflow_run_id)

    async def superseded_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            await manager.get_or_create_for_workflow_run(
                workflow_run=workflow_run, url="https://example.com", browser_session_id=session_id
            )

    acquisition = asyncio.create_task(superseded_attempt())
    try:
        await detaching.wait()
        acquisition.cancel()
        await asyncio.sleep(0)
        release_detach.set()
        with pytest.raises(asyncio.CancelledError):
            await acquisition
    finally:
        successor_exit.set()

    assert detached == [True]
    stale.close.assert_not_awaited()
    assert sessions._browser_sessions[session_id].browser_state is successor
    assert manager.pages[workflow_run_id] is successor


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_a_replaced_attempt_cannot_publish_after_its_successor_exits() -> None:
    workflow_run_id = "wfr_displaced_publisher"
    manager = RealBrowserManager()
    stale = _owned_browser_state()
    registered, successor_gone = asyncio.Event(), asyncio.Event()

    async def replaced_attempt() -> bool:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            registered.set()
            await successor_gone.wait()
            return manager._publish_run_browser(workflow_run_id, stale, exclusive=True)

    replaced = asyncio.create_task(replaced_attempt())
    await registered.wait()
    with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
        pass
    successor_gone.set()

    assert await replaced is False
    assert workflow_run_id not in manager.pages


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_superseded_cleanup_leaves_the_successors_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow_run_id = "wfr_superseded_cleanup"
    manager = RealBrowserManager()
    successor = _owned_browser_state()
    _patch_forge_app(monkeypatch, manager, MagicMock())
    registered, successor_published = asyncio.Event(), asyncio.Event()

    async def superseded_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            registered.set()
            await successor_published.wait()
            await manager.cleanup_for_workflow_run(workflow_run_id, task_ids=[], close_browser_on_completion=True)

    superseded = asyncio.create_task(superseded_attempt())
    await registered.wait()
    with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
        assert manager._publish_run_browser(workflow_run_id, successor, exclusive=True)
        successor_published.set()
        await superseded

        successor.close.assert_not_awaited()
        assert manager.pages[workflow_run_id] is successor


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_deferred_close_is_not_handed_to_a_revoked_execution_that_never_adopted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A newer binding of the same attempt registers without adopting and is revoked by an even newer one that leaves:
    # nobody can dispose of the deferred browser except its own drain.
    workflow_run_id = "wfr_revoked_non_adopter"
    manager = RealBrowserManager()
    browser = _owned_browser_state()
    _patch_forge_app(monkeypatch, manager, MagicMock())
    assert registries.try_stream_ref_inc(workflow_run_id) is True
    deferred, a_exit, b_registered, b_exit = (asyncio.Event() for _ in range(4))

    async def deferring_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            assert manager._publish_run_browser(workflow_run_id, browser, exclusive=True)
            await manager.cleanup_for_workflow_run(workflow_run_id, task_ids=[], close_browser_on_completion=True)
            deferred.set()
            await a_exit.wait()

    async def non_adopting_binding() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            b_registered.set()
            await b_exit.wait()

    async def revoking_binding() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            pass

    first = asyncio.create_task(deferring_attempt())
    await deferred.wait()
    non_adopter = asyncio.create_task(non_adopting_binding())
    await b_registered.wait()
    await asyncio.create_task(revoking_binding())
    a_exit.set()
    await first

    await registries.stream_ref_dec(workflow_run_id)
    b_exit.set()
    await non_adopter

    browser.close.assert_awaited_once()
    assert workflow_run_id not in manager.pages


@pytest.mark.asyncio
@pytest.mark.usefixtures("tracked_runs")
async def test_deferred_close_leaves_the_session_lease_with_the_execution_that_adopted_its_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow_run_id = "wfr_lease_handover"
    manager = RealBrowserManager()
    browser = _owned_browser_state()
    sessions = MagicMock()
    sessions.release_browser_session = AsyncMock(return_value=True)
    _patch_forge_app(monkeypatch, manager, sessions)
    assert registries.try_stream_ref_inc(workflow_run_id) is True
    deferred, a_exit, adopted, b_exit = (asyncio.Event() for _ in range(4))

    async def deferring_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 1):
            assert manager._publish_run_browser(workflow_run_id, browser, exclusive=False)
            manager._store_session_lease(
                workflow_run_id,
                _PersistentSessionLease(
                    session_id="pbs_handover",
                    organization_id="org_test",
                    runnable_id=workflow_run_id,
                    browser_state=browser,
                ),
            )
            await manager.cleanup_for_workflow_run(
                workflow_run_id,
                task_ids=[],
                close_browser_on_completion=False,
                browser_session_id="pbs_handover",
                organization_id="org_test",
            )
            deferred.set()
            await a_exit.wait()

    async def adopting_attempt() -> None:
        with run_liveness.track_run(workflow_run_id, "workflow_run", 2):
            assert manager.get_for_workflow_run(workflow_run_id) is browser
            adopted.set()
            await b_exit.wait()

    first = asyncio.create_task(deferring_attempt())
    await deferred.wait()
    adopter = asyncio.create_task(adopting_attempt())
    await adopted.wait()
    a_exit.set()
    await first

    await registries.stream_ref_dec(workflow_run_id)

    sessions.release_browser_session.assert_not_awaited()
    browser.close.assert_not_awaited()
    assert manager._persistent_session_leases[workflow_run_id].browser_state is browser
    b_exit.set()
    await adopter


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["task", "workflow", "task_v2"])
async def test_actual_acquisition_binds_before_first_navigation_and_keeps_same_owner_generation(
    monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    """Exercise manager acquisition and the real get_or_create_page; only browser IO is substituted."""
    manager = RealBrowserManager()
    sent: list[str | None] = []
    monkeypatch.setattr(
        real_browser_state_module.app.AGENT_FUNCTION,
        "set_browser_run_http_cache",
        lambda context, generation, **kwargs: sent.append(generation),
    )
    monkeypatch.setattr(real_browser_state_module.app.AGENT_FUNCTION, "on_browser_run_released", lambda _: None)
    context = MagicMock()
    page = MagicMock(url="about:blank")
    context.new_page = AsyncMock(return_value=page)
    state = RealBrowserState(pw=MagicMock(), browser_context=context)
    working = None

    async def get_page():
        return working

    async def set_page(page, index):
        nonlocal working
        working = page

    observed = []

    async def navigate(**kwargs):
        observed.append((state._run_http_cache_bound, sent[-1], state.runtime_event_context))

    monkeypatch.setattr(state, "get_working_page", get_page)
    monkeypatch.setattr(state, "set_working_page", set_page)
    monkeypatch.setattr(state, "_close_all_other_pages", AsyncMock())
    monkeypatch.setattr(state, "navigate_to_url", navigate)
    monkeypatch.setattr(state, "_arm_display_recorder", lambda: None)
    monkeypatch.setattr(state, "_note_working_page_ready", lambda page: None)
    monkeypatch.setattr(manager, "_create_browser_state", AsyncMock(return_value=state))
    monkeypatch.setattr(manager, "_start_frame_publisher", AsyncMock())
    monkeypatch.setattr(real_browser_manager, "_record_run_timezone_receipt", AsyncMock())
    monkeypatch.setattr(real_browser_manager, "_retain_run_dialog_answers", lambda *args, **kwargs: None)
    workflow = make_workflow_run("wr_cache_owner")
    workflow.browser_address = None
    task = MagicMock(
        task_id="tsk_cache_owner", workflow_run_id=None, browser_address=None, url="https://fixture.invalid/"
    )
    task.requested_by = None
    with patch_browser_manager_app() as mock_app:
        configure_browser_context_acquired_hook(mock_app)
        if owner == "task":
            await manager.get_or_create_for_task(task)
            await manager.get_or_create_for_task(task)
        else:
            await manager.get_or_create_for_workflow_run(
                workflow, url="https://fixture.invalid/", navigate=owner != "task_v2"
            )
            acquired_generation = sent[-1]
            await manager.get_or_create_for_workflow_run(workflow)
            assert sent[-1] == acquired_generation
            if owner == "task_v2":
                assert observed == []
                await state.navigate_to_url(page=page, url="https://fixture.invalid/")
        assert len(observed) == 1
        assert observed[0][0] is True and observed[0][1] == sent[-1]
        assert len(sent) == 2  # initial attachment, then authoritative owner; reacquisition is idempotent
        assert (observed[0][2].task_id if owner == "task" else observed[0][2].workflow_run_id) == (
            task.task_id if owner == "task" else workflow.workflow_run_id
        )
        state.mark_run_released()
        assert sent[-1] is None
        if owner == "task":
            await manager.get_or_create_for_task(task)
        else:
            await manager.get_or_create_for_workflow_run(workflow)
        assert sent[-1] not in (None, observed[0][1])
