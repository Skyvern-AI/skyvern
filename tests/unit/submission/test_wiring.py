from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.config import Settings, settings
from skyvern.forge.agent import ForgeAgent
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.webeye.browser_artifacts import BrowserArtifacts


def _task(task_id: str = "tsk_1", organization_id: str = "o_1") -> MagicMock:
    task = MagicMock()
    task.task_id = task_id
    task.organization_id = organization_id
    task.webhook_callback_url = None
    return task


def _step(step_id: str = "stp_1", task_id: str = "tsk_1") -> MagicMock:
    step = MagicMock()
    step.step_id = step_id
    step.task_id = task_id
    return step


def _browser_state() -> MagicMock:
    browser_state = MagicMock()
    browser_state.browser_artifacts = BrowserArtifacts()
    browser_state.browser_context = None
    return browser_state


def _workflow() -> MagicMock:
    workflow = MagicMock()
    workflow.workflow_id = "wf_1"
    return workflow


def _workflow_run() -> MagicMock:
    workflow_run = MagicMock()
    workflow_run.workflow_run_id = "wr_1"
    return workflow_run


@pytest.mark.asyncio
async def test_workflow_debug_artifacts_use_step_archive_when_hmac_signing_is_configured() -> None:
    service = WorkflowService()
    browser_state = _browser_state()
    last_task = _task()
    last_step = _step()
    workflow = _workflow()
    workflow_run = _workflow_run()
    persist_archive = AsyncMock()

    with (
        patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", '{"current_kid":"test"}'),
        patch("skyvern.forge.sdk.workflow.service.app") as mock_app,
    ):
        mock_app.DATABASE.tasks.get_latest_step = AsyncMock(return_value=last_step)
        service._persist_debug_artifacts_bundled = persist_archive  # type: ignore[method-assign]

        await service.persist_debug_artifacts(browser_state, last_task, workflow, workflow_run)

    persist_archive.assert_awaited_once_with(
        browser_state, last_step, workflow, workflow_run, browser_session_id=None, attempt_number=None
    )


def test_submission_signal_shadow_setting_defaults_off() -> None:
    assert Settings.model_fields["SKYVERN_SUBMISSION_SIGNAL_SHADOW"].default is False


@pytest.mark.asyncio
async def test_wiring_persists_har_when_shadow_scheduler_setup_fails() -> None:
    agent = ForgeAgent()
    service = WorkflowService()
    task = _task()
    browser_state = _browser_state()
    last_step = _step()
    workflow = _workflow()
    workflow_run = _workflow_run()
    har_data = b'{"log":{"entries":[]}}'

    with (
        patch("skyvern.forge.sdk.submission.shadow.settings.SKYVERN_SUBMISSION_SIGNAL_SHADOW", True),
        patch(
            "skyvern.forge.sdk.submission.shadow._prune_pending",
            side_effect=RuntimeError("scheduler setup failed"),
        ),
        patch("skyvern.forge.agent.skyvern_context.current", return_value=None),
        patch("skyvern.forge.agent.app") as agent_app,
        patch("skyvern.forge.sdk.workflow.service.app") as workflow_app,
    ):
        agent_app.BROWSER_MANAGER.cleanup_for_task = AsyncMock(return_value=browser_state)
        agent_app.BROWSER_MANAGER.get_video_artifacts = AsyncMock(return_value=[])
        agent_app.BROWSER_MANAGER.get_har_data = AsyncMock(return_value=har_data)
        agent_app.BROWSER_MANAGER.get_browser_console_log = AsyncMock(return_value=b"")
        agent_app.ARTIFACT_MANAGER.create_task_archive = AsyncMock()
        workflow_app.BROWSER_MANAGER.get_browser_console_log = AsyncMock(return_value=b"")
        workflow_app.BROWSER_MANAGER.get_har_data = AsyncMock(return_value=har_data)
        workflow_app.ARTIFACT_MANAGER.create_task_archive = AsyncMock()

        await agent.cleanup_browser_and_create_artifacts(True, last_step, task, browser_session_id="pbs_1")
        await service._persist_debug_artifacts_bundled(browser_state, last_step, workflow, workflow_run)

    agent_app.ARTIFACT_MANAGER.create_task_archive.assert_awaited_once_with(
        step=last_step,
        entries={"har.har": (ArtifactType.HAR, har_data)},
    )
    workflow_app.ARTIFACT_MANAGER.create_task_archive.assert_awaited_once_with(
        step=last_step,
        entries={"har.har": (ArtifactType.HAR, har_data)},
        workflow_run_id=workflow_run.workflow_run_id,
    )
