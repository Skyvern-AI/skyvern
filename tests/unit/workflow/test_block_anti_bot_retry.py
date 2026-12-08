from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.workflow.models import block as block_module
from skyvern.forge.sdk.workflow.models.block import Block, ComputerUseBlock, TaskBlock
from skyvern.schemas.workflows import BlockStatus
from tests.unit._task_block_fakes import mock_block_execute_deps, output_parameter
from tests.unit.helpers import make_organization, make_task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_category",
    [None, [{"category": "ANTI_BOT_DETECTION", "confidence_float": 0.9, "reasoning": "captcha"}]],
    ids=["classified_from_reason", "recorded_category"],
)
# A computer_use block runs the computer use agent, whose output names its model, unless the server sets
# COMPUTER_USE_STEP_LOOP or the block's engine has no adapter for the agent.
@pytest.mark.parametrize(
    ("block_type", "fields", "step_loop", "ran_agent"),
    [
        (TaskBlock, {}, False, False),
        (ComputerUseBlock, {}, False, True),
        (ComputerUseBlock, {}, True, False),
        (ComputerUseBlock, {"engine": "openai-cua"}, False, False),
    ],
    ids=["task", "computer_use", "computer_use_step_loop", "computer_use_other_engine"],
)
@pytest.mark.parametrize(
    ("refusal", "max_retries"),
    [(None, 1), ("Run effects cannot be replayed", 1), (None, 0)],
    ids=["retry_allowed", "retry_refused", "no_retries"],
)
async def test_a_task_block_failing_on_captcha_text_retries_as_configured(
    failure_category: list | None,
    block_type: type[TaskBlock] | type[ComputerUseBlock],
    fields: dict[str, str],
    step_loop: bool,
    ran_agent: bool,
    refusal: str | None,
    max_retries: int,
) -> None:
    block = block_type(
        label="nav",
        url="https://example.com",
        navigation_goal="go",
        output_parameter=output_parameter(),
        max_retries=max_retries,
        **fields,
    )
    now = datetime.now(timezone.utc)
    organization = make_organization(now)
    first = make_task(
        now,
        organization,
        task_id="tsk_first",
        status=TaskStatus.failed,
        failure_reason="Page blocked by captcha challenge",
        failure_category=failure_category,
    )
    second = make_task(now, organization, task_id="tsk_second", status=TaskStatus.completed)

    with (
        skyvern_context.scoped(SkyvernContext()),
        mock_block_execute_deps(working_page_url="https://example.com") as deps,
        patch.object(Block, "record_output_parameter_value", new_callable=AsyncMock),
        patch.object(block_module.settings, "COMPUTER_USE_STEP_LOOP", step_loop),
    ):
        block_module.app.AGENT_FUNCTION.get_computer_surface = AsyncMock(return_value=object())
        deps.tasks_db.get_latest_step = AsyncMock(return_value=None)
        block_module.app.AGENT_FUNCTION.get_workflow_run_retry_refusal = AsyncMock(
            return_value=refusal, side_effect=AssertionError("unexpected retry check") if max_retries == 0 else None
        )
        deps.browser_manager.get_for_workflow_run = MagicMock(return_value=None)
        deps.tasks_db.get_last_task_for_workflow_run = AsyncMock(side_effect=[None, first])
        deps.tasks_db.get_task = AsyncMock(side_effect=[first, second])
        deps.agent.create_task_and_step_from_block = AsyncMock(
            side_effect=[(first, SimpleNamespace(step_id="stp_first")), (second, SimpleNamespace(step_id="stp_second"))]
        )
        block_module.app.STORAGE = MagicMock(
            get_current_attempt_downloaded_files=AsyncMock(return_value=[]),
            get_downloaded_file_signature_aliases=MagicMock(return_value=()),
        )
        block_module.app.WORKFLOW_SERVICE.get_recent_task_screenshot_artifacts = AsyncMock(return_value=[])
        block_module.app.WORKFLOW_SERVICE.get_recent_workflow_screenshot_artifacts = AsyncMock(return_value=[])

        result = await block.execute(
            workflow_run_id="wr_task_block_test", workflow_run_block_id="wrb_test", organization_id="o_test"
        )

    assert result.success is (refusal is None and max_retries > 0)
    assert result.status == (BlockStatus.completed if result.success else BlockStatus.failed)
    assert isinstance(result.output_parameter_value, dict)
    assert result.output_parameter_value["task_id"] == ("tsk_second" if result.success else "tsk_first")
    assert ("model" in result.output_parameter_value) is ran_agent
    if refusal:
        assert result.failure_reason is not None
        assert "retry" in result.failure_reason.lower()
        assert "refused" in result.failure_reason.lower()
        assert refusal in result.failure_reason
    elif not max_retries:
        assert result.failure_reason == first.failure_reason
