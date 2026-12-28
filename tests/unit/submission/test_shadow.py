from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from structlog.testing import capture_logs

from skyvern.forge.sdk.models import Step, StepStatus
from skyvern.forge.sdk.schemas.tasks import Task, TaskStatus
from skyvern.forge.sdk.submission import shadow
from skyvern.schemas.steps import AgentStepOutput, BrowserMetadata
from skyvern.webeye.actions.actions import ClickAction
from skyvern.webeye.actions.responses import ActionResult
from skyvern.webeye.browser_artifacts import BrowserArtifacts
from skyvern.webeye.browser_state import BrowserState

NOW = datetime(2026, 7, 9, 12, 0, 0)


def _task(task_id: str = "task-1", *, workflow_run_id: str | None = None) -> Task:
    return Task(
        task_id=task_id,
        status=TaskStatus.completed,
        created_at=NOW,
        modified_at=NOW,
        organization_id="org-1",
        workflow_run_id=workflow_run_id,
        url="https://example.com/form",
    )


def _step(
    step_id: str,
    order: int,
    *,
    task_id: str = "task-1",
    url: str = "https://example.com/form",
    action: ClickAction | None = None,
) -> Step:
    pairs = [] if action is None else [(action, [ActionResult(success=True)])]
    return Step(
        created_at=NOW + timedelta(seconds=order * 10),
        modified_at=NOW + timedelta(seconds=order * 10 + 5),
        task_id=task_id,
        step_id=step_id,
        status=StepStatus.completed,
        output=AgentStepOutput(
            actions_and_results=pairs,
            browser_metadata=BrowserMetadata(website_url=url),
        ),
        order=order,
        is_last=False,
        organization_id="org-1",
    )


def _browser_state() -> BrowserState:
    return cast(
        BrowserState,
        SimpleNamespace(
            browser_artifacts=BrowserArtifacts(),
        ),
    )


@pytest.fixture(autouse=True)
def _clear_pending_tasks() -> None:
    shadow._PENDING_SUBMISSION_SHADOW_TASKS.clear()
    yield
    shadow._PENDING_SUBMISSION_SHADOW_TASKS.clear()


def test_flag_off_returns_before_pruning_or_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shadow.settings, "SKYVERN_SUBMISSION_SIGNAL_SHADOW", False)
    monkeypatch.setattr(shadow, "_prune_pending", Mock(side_effect=AssertionError("must not prune")))
    task = _task()
    last_step = _step("step-1", 1)

    with capture_logs() as logs:
        scheduled = shadow.schedule_submission_signal_shadow(
            har_data=b"",
            browser_state=_browser_state(),
            last_step=last_step,
            task=task,
        )

    assert scheduled is None
    assert shadow._PENDING_SUBMISSION_SHADOW_TASKS == set()
    assert logs == []


def test_scheduler_swallows_setup_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    log = SimpleNamespace(debug=Mock())
    monkeypatch.setattr(shadow.settings, "SKYVERN_SUBMISSION_SIGNAL_SHADOW", True)
    monkeypatch.setattr(shadow, "_prune_pending", Mock(side_effect=RuntimeError("private scheduler detail")))
    monkeypatch.setattr(shadow, "LOG", log)

    scheduled = shadow.schedule_submission_signal_shadow(
        har_data=b"",
        browser_state=_browser_state(),
        last_step=_step("step-1", 1),
        task=_task(),
    )

    assert scheduled is None
    log.debug.assert_called_once_with("submission_shadow_schedule_failed", error_type="RuntimeError")


@pytest.mark.asyncio
async def test_runner_swallows_errors_without_logging_exception_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "raw-value?token=do-not-log"
    database = SimpleNamespace(
        tasks=SimpleNamespace(get_task_steps=AsyncMock(side_effect=ValueError(secret))),
        artifacts=SimpleNamespace(),
        observer=SimpleNamespace(),
    )
    monkeypatch.setattr(shadow.app, "DATABASE", database)

    with capture_logs() as logs:
        await shadow.run_submission_signal_shadow(
            har_data=b"",
            browser_state=_browser_state(),
            last_step=_step("step-1", 1),
            task=_task(),
        )

    events = [record for record in logs if record["event"] == "submission_signal_shadow"]
    assert len(events) == 1
    assert events[0]["status"] == "error"
    assert events[0]["error_stage"] == "load_tasks"
    assert events[0]["error_type"] == "ValueError"
    assert secret not in str(events[0])
    assert "error" not in events[0] or events[0]["error"] != secret
