"""Loop values are grounded by the extraction block before iteration."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager, WorkflowRunContext
from skyvern.forge.sdk.workflow.models.block import ExtractionBlock
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, ParameterType
from skyvern.services import task_v2_service


def _output_param() -> OutputParameter:
    now = datetime.now(timezone.utc)
    return OutputParameter(
        parameter_type=ParameterType.OUTPUT,
        key="loop_out",
        description="d",
        output_parameter_id="op",
        workflow_id="w",
        created_at=now,
        modified_at=now,
    )


@pytest.mark.asyncio
async def test_loop_values_are_grounded_by_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop runs over values that nobody read from the page, or opens a link that holds a password v3 made."""
    name, password = "new_account_password_cafe0001", "Rk7!tq2Wz%m9Lx4c"
    database, service, manager = MagicMock(), MagicMock(), WorkflowContextManager()
    database.observer.create_thought = AsyncMock(return_value=MagicMock())
    database.observer.update_thought = AsyncMock(return_value=MagicMock())
    service.create_output_parameter_for_block = AsyncMock(return_value=_output_param())
    run = manager.workflow_run_contexts["wr"] = WorkflowRunContext("t", "w", "wpid", "wr", manager.aws_client)
    monkeypatch.setattr(task_v2_service.app, "DATABASE", database)
    monkeypatch.setattr(task_v2_service.app, "WORKFLOW_SERVICE", service)
    monkeypatch.setattr(task_v2_service.app, "WORKFLOW_CONTEXT_MANAGER", manager)

    async def extract(block: ExtractionBlock, **_: object) -> SimpleNamespace:
        (key,) = (field for field in block.data_schema["properties"] if field.startswith("loop_values_"))
        read = {key: ["https://example.org/1", f"https://example.org/?p={password}"], "is_loop_value_link": True}
        answer = {"extracted_information": read}
        return SimpleNamespace(success=True, status="completed", output_parameter_value=answer)

    monkeypatch.setattr(ExtractionBlock, "execute_safe", extract)
    task = AsyncMock(return_value={"navigation_goal": "Open the link", "thoughts": ""})
    monkeypatch.setattr(task_v2_service, "_get_task_v2_llm_api_handler", lambda *_: task)
    with skyvern_context.scoped(skyvern_context.SkyvernContext(new_account_passwords={name: password})):
        loop, *_ = await task_v2_service._generate_loop_task(
            task_v2=MagicMock(observer_cruise_id="tsk", organization_id="o"),
            workflow_id="w",
            workflow_permanent_id="wpid",
            workflow_run_id="wr",
            plan="loop over the top schools",
            browser_state=MagicMock(),
            original_url="https://example.com",
            scraped_page=MagicMock(screenshots=[]),
        )
        values = await loop.get_loop_over_parameter_values(run, "wr", "wrb")

    assert values == ["https://example.org/1", f"https://example.org/?p={name}"]
