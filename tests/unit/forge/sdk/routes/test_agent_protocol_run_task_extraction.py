"""run_task with a caller-supplied url must still derive an extraction goal (#10293)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks

from skyvern.forge.sdk.routes import agent_protocol
from skyvern.schemas.runs import RunEngine, TaskRunRequest


@pytest.mark.asyncio
async def test_run_task_with_url_keeps_url_and_sets_extraction_goal(monkeypatch: pytest.MonkeyPatch) -> None:
    org = SimpleNamespace(organization_id="org_123", max_steps_per_run=None)
    monkeypatch.setattr(agent_protocol.analytics, "capture", MagicMock())
    monkeypatch.setattr(
        agent_protocol.PermissionCheckerFactory,
        "get_instance",
        MagicMock(return_value=SimpleNamespace(check=AsyncMock())),
    )
    monkeypatch.setattr(agent_protocol.app.RATE_LIMITER, "rate_limit_submit_run", AsyncMock())
    monkeypatch.setattr(agent_protocol, "_assert_files_attachable", AsyncMock())
    monkeypatch.setattr(agent_protocol, "_validate_enterprise_gated_task_run_features", AsyncMock())
    monkeypatch.setattr(agent_protocol, "_schedule_task_run_created", MagicMock())
    monkeypatch.setattr(agent_protocol, "_redact_browser_session_addresses", AsyncMock())
    monkeypatch.setattr(agent_protocol.task_v1_service, "reject_masked_extra_http_headers", MagicMock())
    monkeypatch.setattr(
        agent_protocol.task_v1_service,
        "generate_task",
        AsyncMock(
            return_value=SimpleNamespace(
                url="https://generated.example.com",
                navigation_goal="generated navigation goal",
                navigation_payload={"generated": True},
                data_extraction_goal="Extract the title of the top post",
                extracted_information_schema={"type": "object"},
            )
        ),
    )
    task_response = SimpleNamespace(
        task_id="tsk_123",
        status="created",
        extracted_information=None,
        failure_reason=None,
        created_at=datetime(2026, 12, 24, tzinfo=UTC),
        modified_at=datetime(2026, 12, 24, tzinfo=UTC),
        navigation_goal="Get the title of the top post",
        url="https://news.ycombinator.com",
        webhook_callback_url=None,
        totp_identifier=None,
        totp_verification_url=None,
        proxy_location=None,
        max_steps_per_run=None,
        extracted_information_schema={"type": "object"},
        error_code_mapping=None,
    )
    run_task = AsyncMock(return_value=(task_response, RunEngine.skyvern_v1))
    monkeypatch.setattr(agent_protocol.task_v1_service, "run_task", run_task)

    await agent_protocol.run_task(
        request=MagicMock(),
        background_tasks=BackgroundTasks(),
        run_request=TaskRunRequest(
            prompt="Get the title of the top post",
            url="https://news.ycombinator.com",
            engine=RunEngine.skyvern_v1,
        ),
        caller=SimpleNamespace(organization=org, caller_type="api"),
        user_id="user_123",
        x_api_key=None,
        x_user_agent=None,
    )

    task_request = run_task.await_args.kwargs["task"]
    assert task_request.url == "https://news.ycombinator.com"
    assert task_request.navigation_goal == "Get the title of the top post"
    assert task_request.data_extraction_goal == "Extract the title of the top post"
    assert task_request.extracted_information_schema == {"type": "object"}
