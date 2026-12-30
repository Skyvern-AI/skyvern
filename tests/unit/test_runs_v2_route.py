import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException, Request, Response
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from skyvern.constants import SKYVERN_MCP_USER_AGENT, SKYVERN_UI_USER_AGENT
from skyvern.exceptions import WorkflowNotFound
from skyvern.forge.api_app import register_agent_route_aliases
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.db.exceptions import OTPRequestAlreadyBoundError, RunsListSearchCanceled
from skyvern.forge.sdk.db.list_totals import ListTotal
from skyvern.forge.sdk.db.models import WorkflowModel
from skyvern.forge.sdk.db.repositories.workflow_run_attempts import WorkflowRunAttemptSummary
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.tasks import Task, TaskStatus
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow import retry_policy
from skyvern.forge.sdk.workflow.models.tags import CallerType, TagSource
from skyvern.forge.sdk.workflow.models.workflow import (
    WorkflowRequestBody,
    WorkflowRun,
    WorkflowRunStatus,
    workflow_run_status_for_reads,
)
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.run_enums import RunEngine, RunType
from skyvern.schemas.runs import MAX_SEARCH_FETCH_LIMIT, TaskRunRequest
from skyvern.utils.json_response import dumps_compact_json
from tests.unit._otp_route_fakes import matched_route_request
from tests.unit.force_stub_app import make_workflow_run_attempts_fake
from tests.unit.shared_route_app import shared_route_app
from tests.unit.statement_timeout_fakes import statement_timeout_error


def _caller(org_id: str = "org_123") -> SimpleNamespace:
    return SimpleNamespace(
        organization=SimpleNamespace(organization_id=org_id),
        caller_id="user_123",
        caller_type=CallerType.USER,
    )


@pytest.mark.asyncio
async def test_get_runs_enriches_retry_state_preserving_tasks_and_order(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 4, 1, tzinfo=UTC)
    next_attempt_at = now + timedelta(minutes=5)
    retrying_run = WorkflowRun(
        workflow_run_id="wr_retrying",
        workflow_id="wf_123",
        workflow_permanent_id="wpid_123",
        organization_id="org_123",
        status=WorkflowRunStatus.failed,
        created_at=now,
        modified_at=now,
        finished_at=now,
    )
    completed_run = retrying_run.model_copy(
        update={"workflow_run_id": "wr_completed", "status": WorkflowRunStatus.completed}
    )
    revoked_run = retrying_run.model_copy(update={"workflow_run_id": "wr_revoked"})
    task = Task(
        task_id="tsk_123",
        organization_id="org_123",
        url="https://example.com",
        status=TaskStatus.completed,
        created_at=now,
        modified_at=now,
    )
    task_before = task.model_dump()
    attempts = make_workflow_run_attempts_fake()
    attempts.get_latest_attempt_summaries_for_runs.return_value = {
        "wr_retrying": WorkflowRunAttemptSummary(
            workflow_run_id="wr_retrying",
            attempt_number=1,
            retry_decision="retry",
            next_attempt_at=next_attempt_at,
            next_attempt_prepared_at=None,
        ),
        "wr_completed": WorkflowRunAttemptSummary(
            workflow_run_id="wr_completed",
            attempt_number=2,
            retry_decision="final",
            next_attempt_at=None,
            next_attempt_prepared_at=None,
        ),
        # A cancel during the delay keeps the scheduled time on the row; the list must not advertise it.
        "wr_revoked": WorkflowRunAttemptSummary(
            workflow_run_id="wr_revoked",
            attempt_number=1,
            retry_decision="revoked",
            next_attempt_at=next_attempt_at,
            next_attempt_prepared_at=None,
        ),
    }
    workflow_runs = SimpleNamespace(
        get_all_runs=AsyncMock(return_value=[retrying_run, task, completed_run, revoked_run])
    )
    monkeypatch.setattr(
        agent_protocol.app, "DATABASE", SimpleNamespace(workflow_runs=workflow_runs, workflow_run_attempts=attempts)
    )
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", WorkflowService())
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    response = await agent_protocol.get_runs(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=2,
        page_size=5,
        status=[WorkflowRunStatus.failed, WorkflowRunStatus.completed],
        search_key="example",
    )

    rows = json.loads(response.body)
    assert len(rows) == 4
    assert rows[0]["workflow_run_id"] == "wr_retrying"
    assert rows[0]["attempt"] == 1
    assert rows[0]["retry_pending"] is True
    assert rows[0]["next_attempt_at"] == next_attempt_at.isoformat()
    assert rows[1] == json.loads(dumps_compact_json(task_before))
    assert task.model_dump() == task_before
    assert rows[2]["workflow_run_id"] == "wr_completed"
    assert rows[2]["attempt"] == 2
    assert rows[2]["retry_pending"] is False
    assert rows[2]["next_attempt_at"] is None
    assert rows[3]["workflow_run_id"] == "wr_revoked"
    assert rows[3]["retry_pending"] is False
    assert rows[3]["next_attempt_at"] is None
    workflow_runs.get_all_runs.assert_awaited_once_with(
        "org_123",
        page=2,
        page_size=5,
        status=[WorkflowRunStatus.failed, WorkflowRunStatus.completed],
        search_key="example",
        project_status_for_reads=True,
    )
    await _assert_get_runs_projects_strict_unstarted_reservation_as_queued(monkeypatch)


async def _assert_get_runs_projects_strict_unstarted_reservation_as_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 20, tzinfo=UTC)
    reserved = WorkflowRun(
        workflow_run_id="wr_reserved",
        workflow_id="wf_123",
        workflow_permanent_id="wpid_123",
        organization_id="org_123",
        status=WorkflowRunStatus.running,
        otp_request_id="otp_reserved",
        created_at=now,
        modified_at=now,
    )
    workflow_runs = SimpleNamespace(get_all_runs=AsyncMock(return_value=[reserved]))
    monkeypatch.setattr(
        agent_protocol.app,
        "DATABASE",
        SimpleNamespace(workflow_runs=workflow_runs, workflow_run_attempts=make_workflow_run_attempts_fake()),
    )
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", WorkflowService())
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    response = await agent_protocol.get_runs(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=1,
        page_size=10,
        status=[WorkflowRunStatus.queued],
        search_key=None,
    )

    assert json.loads(response.body)[0]["status"] == WorkflowRunStatus.queued.value
    assert reserved.status == WorkflowRunStatus.running


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "run_types", [(RunType.workflow_run,), (RunType.task_v1,), (RunType.workflow_run, RunType.task_v1)]
)
async def test_get_runs_v2_serializes_mapping_rows_from_database(
    monkeypatch: pytest.MonkeyPatch, run_types: tuple[RunType, ...]
) -> None:
    rows = [
        {
            "task_run_id": f"tr_{run_type.value}",
            "run_id": "wr_123" if run_type == RunType.workflow_run else "tsk_123",
            "task_run_type": run_type.value,
            "status": "completed",
            "title": "Run",
            "started_at": None,
            "finished_at": None,
            "created_at": "2026-04-01T00:00:00Z",
            "workflow_permanent_id": "wpid_123" if run_type == RunType.workflow_run else None,
            "workflow_deleted": False,
            "script_run": False,
            "trigger_type": "mcp" if run_type == RunType.workflow_run else None,
            "failure_reason": None,
        }
        for run_type in run_types
    ]
    mock_workflow_runs = SimpleNamespace(
        get_all_runs_v2=AsyncMock(return_value=[dict(row, searchable_text="Run") for row in rows]),
        count_all_runs_v2=AsyncMock(return_value=ListTotal(MAX_SEARCH_FETCH_LIMIT, capped=True)),
    )
    mock_database = SimpleNamespace(
        workflow_runs=mock_workflow_runs,
        workflow_run_attempts=make_workflow_run_attempts_fake(),
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)

    response = await agent_protocol.get_runs_v2(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=2,
        page_size=5,
        search_key="abc",
        run_type=list(run_types),
        failure_category=None,
    )

    mock_workflow_runs.get_all_runs_v2.assert_awaited_once_with(
        "org_123",
        page=2,
        page_size=5,
        status=None,
        search_key="abc",
        run_type=[run_type.value for run_type in run_types],
        workflow_permanent_ids=None,
        run_tags=None,
        failure_category=None,
        exclude_ember_runs=False,
    )
    assert json.loads(response.body) == [
        {
            **row,
            "created_by": None,
            "requested_by": None,
            "attempt": 1,
            "retry_pending": False,
            "next_attempt_at": None,
        }
        for row in rows
    ]
    assert "X-Total-Count" not in response.headers

    counted = await agent_protocol.get_runs_v2(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=2,
        page_size=5,
        search_key="abc",
        run_type=list(run_types),
        failure_category=None,
        include_total=True,
    )

    assert counted.body == response.body
    assert counted.headers["X-Total-Count"] == str(MAX_SEARCH_FETCH_LIMIT)
    assert counted.headers["X-Total-Count-Capped"] == "true"

    # The list's search-scope role lookups succeed; the count's fail, which must drop only the headers.
    role_lookups: list[str] = []

    async def _role_allows(_principal: Any, action: str) -> bool:
        role_lookups.append(action)
        if len(role_lookups) > 2:
            raise RuntimeError("role lookup unavailable")
        return True

    monkeypatch.setattr(agent_protocol.app.AGENT_FUNCTION, "role_allows", _role_allows)
    degraded = await agent_protocol.get_runs_v2(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=2,
        page_size=5,
        search_key="abc",
        run_type=list(run_types),
        failure_category=None,
        include_total=True,
    )

    assert degraded.body == response.body
    assert "X-Total-Count" not in degraded.headers
    assert "X-Total-Count-Capped" not in degraded.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finished_seconds_ago", "decision", "prepared", "pending"),
    [
        (30, None, False, True),
        (600, None, False, True),
        (601, None, False, False),
        (601, "retry", False, True),
        (30, "retry", True, False),
        (30, "revoked", False, False),
    ],
)
async def test_get_runs_v2_applies_retry_decision_grace_window(
    monkeypatch: pytest.MonkeyPatch,
    finished_seconds_ago: int,
    decision: str | None,
    prepared: bool,
    pending: bool,
) -> None:
    now = datetime(2026, 4, 1, tzinfo=UTC).replace(tzinfo=None)
    next_attempt_at = now + timedelta(minutes=5) if decision else None
    monkeypatch.setattr(retry_policy, "naive_utc_now", lambda: now)
    mock_workflow_runs = SimpleNamespace(
        get_all_runs_v2=AsyncMock(
            return_value=[
                {
                    "task_run_id": "tr_123",
                    "run_id": "wr_123",
                    "task_run_type": "workflow_run",
                    "status": "completed",
                    "title": "Workflow run",
                    "started_at": None,
                    # The task_runs mirror can lag the canonical workflow_runs row. Retry grace
                    # must use the latter so list and detail agree during that window.
                    "finished_at": None,
                    "workflow_run_finished_at": now - timedelta(seconds=finished_seconds_ago),
                    "created_at": "2026-04-01T00:00:00Z",
                    "workflow_permanent_id": "wpid_123",
                    "workflow_deleted": False,
                    "script_run": False,
                    "trigger_type": "mcp",
                    "searchable_text": "Workflow run",
                }
            ]
        )
    )
    summary = WorkflowRunAttemptSummary(
        workflow_run_id="wr_123",
        attempt_number=2,
        retry_decision=decision,
        next_attempt_prepared_at=now if prepared else None,
        next_attempt_at=next_attempt_at,
    )
    attempts = make_workflow_run_attempts_fake()
    attempts.get_latest_attempt_summaries_for_runs.return_value = {"wr_123": summary}
    mock_database = SimpleNamespace(
        workflow_runs=mock_workflow_runs,
        workflow_run_attempts=attempts,
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)

    response = await agent_protocol.get_runs_v2(
        current_org=SimpleNamespace(organization_id="org_123"),
        page=1,
        page_size=5,
        search_key=None,
        run_type=[RunType.workflow_run],
        failure_category=None,
    )

    assert json.loads(response.body) == [
        {
            "task_run_id": "tr_123",
            "run_id": "wr_123",
            "task_run_type": "workflow_run",
            "status": "completed",
            "title": "Workflow run",
            "started_at": None,
            "finished_at": None,
            "created_at": "2026-04-01T00:00:00Z",
            "workflow_permanent_id": "wpid_123",
            "workflow_deleted": False,
            "script_run": False,
            "trigger_type": "mcp",
            "created_by": None,
            "requested_by": None,
            "failure_reason": None,
            "attempt": 2,
            "retry_pending": pending,
            "next_attempt_at": next_attempt_at.isoformat() if pending and next_attempt_at else None,
        }
    ]


@pytest.mark.asyncio
async def test_get_runs_v2_rejects_workflow_filter_page_beyond_fetch_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_workflow_runs = SimpleNamespace(get_all_runs_v2=AsyncMock(return_value=[]))
    mock_database = SimpleNamespace(workflow_runs=mock_workflow_runs)
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)

    page_size = 100
    page = (MAX_SEARCH_FETCH_LIMIT // page_size) + 1

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.get_runs_v2(
            current_org=SimpleNamespace(organization_id="org_123"),
            page=page,
            page_size=page_size,
            search_key=None,
            workflow_permanent_id=["wpid_x"],
        )

    assert exc_info.value.status_code == 400
    assert str(MAX_SEARCH_FETCH_LIMIT) in exc_info.value.detail
    mock_workflow_runs.get_all_runs_v2.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("search_key", ["bp_123", "pbs_123"])
async def test_get_runs_v2_keeps_indexed_identifier_timeouts_retryable(
    monkeypatch: pytest.MonkeyPatch,
    search_key: str,
) -> None:
    mock_workflow_runs = SimpleNamespace(get_all_runs_v2=AsyncMock(side_effect=statement_timeout_error()))
    mock_database = SimpleNamespace(
        workflow_runs=mock_workflow_runs,
        workflow_run_attempts=make_workflow_run_attempts_fake(),
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.get_runs_v2(
            current_org=SimpleNamespace(organization_id="org_123"),
            page=1,
            page_size=10,
            search_key=search_key,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.headers["Retry-After"]


@pytest.mark.asyncio
async def test_get_runs_v2_does_not_mask_other_database_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only a cancelled statement is the caller's to act on; anything else is still a server fault and
    # must keep reaching the error handlers rather than being reported as a bad request.
    failure = OperationalError("SELECT 1", {}, Exception("connection reset"))
    mock_workflow_runs = SimpleNamespace(get_all_runs_v2=AsyncMock(side_effect=failure))
    mock_database = SimpleNamespace(
        workflow_runs=mock_workflow_runs,
        workflow_run_attempts=make_workflow_run_attempts_fake(),
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)

    with pytest.raises(OperationalError):
        await agent_protocol.get_runs_v2(
            current_org=SimpleNamespace(organization_id="org_123"),
            page=1,
            page_size=10,
            search_key=None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "extra_kwargs", "expected_exclude_child_runs"),
    [
        (agent_protocol.get_workflow_runs_by_id, {}, True),
        (agent_protocol.get_workflow_runs_by_id, {"include_child_runs": True}, False),
        (agent_protocol.get_workflow_runs_by_id_legacy, {}, False),
    ],
)
async def test_get_workflow_runs_by_id_child_filter_depends_on_route(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
    extra_kwargs: dict[str, Any],
    expected_exclude_child_runs: bool,
) -> None:
    received: list[dict[str, Any]] = []

    async def _record_runs_list(**kwargs: Any) -> list[Any]:
        received.append(kwargs)
        return []

    monkeypatch.setattr(
        agent_protocol.app,
        "WORKFLOW_SERVICE",
        SimpleNamespace(get_workflow_runs_for_workflow_permanent_id=_record_runs_list),
    )
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol.app, "AGENT_FUNCTION", SimpleNamespace(role_allows=AsyncMock(return_value=True)))
    expected_call = {
        "workflow_permanent_id": "wpid_123",
        "organization_id": "org_123",
        "page": 2,
        "page_size": 5,
        "status": [WorkflowRunStatus.failed],
        "search_key": "login",
        "error_code": "LOGIN_FAILED",
        "exclude_child_runs": expected_exclude_child_runs,
        "created_at_start": None,
        "created_at_end": None,
        "run_tags": None,
        "project_status_for_reads": True,
        "include_ember_runs": False,
        "workflow_run_ids": None,
    }
    no_filters = {"failure_categories": None, "min_duration_ms": None, "max_duration_ms": None, "trigger_types": None}
    agent_page_filters = {
        "failure_category": ["AUTH_FAILURE", "ANTI_BOT_DETECTION"],
        "min_duration_ms": 1_000,
        "max_duration_ms": 60_000,
        "trigger_type": [WorkflowRunTriggerType.scheduled, WorkflowRunTriggerType.api],
    }

    http_response = Response()
    for filters in ({}, agent_page_filters):
        response = await handler(
            http_response,
            workflow_id="wpid_123",
            page=2,
            page_size=5,
            status=[WorkflowRunStatus.failed],
            search_key="login",
            error_code="LOGIN_FAILED",
            current_org=SimpleNamespace(organization_id="org_123"),
            **filters,
            **extra_kwargs,
        )
        assert response == []

    assert received == [
        expected_call | no_filters,
        expected_call
        | {
            "failure_categories": ["AUTH_FAILURE", "ANTI_BOT_DETECTION"],
            "min_duration_ms": 1_000,
            "max_duration_ms": 60_000,
            "trigger_types": ["scheduled", "api"],
        },
    ]
    assert "X-Total-Count" not in http_response.headers

    # failure_category is projected out for roles without run read access, so filtering by it must not reveal it.
    monkeypatch.setattr(
        agent_protocol.app, "AGENT_FUNCTION", SimpleNamespace(role_allows=AsyncMock(return_value=False))
    )
    for filters, expected_status in (
        ({"min_duration_ms": 60_000, "max_duration_ms": 1_000}, 400),
        ({"failure_category": ["AUTH_FAILURE"]}, 403),
    ):
        with pytest.raises(HTTPException) as rejected:
            await handler(
                Response(),
                workflow_id="wpid_123",
                current_org=SimpleNamespace(organization_id="org_123"),
                **filters,
                **extra_kwargs,
            )
        assert rejected.value.status_code == expected_status

    async def _never_returns(**_kwargs: Any) -> ListTotal:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    # The total is opt-in, and a count that fails, times out or outlives its deadline drops the header, not the list.
    monkeypatch.setattr(agent_protocol, "LIST_TOTAL_DEADLINE_SECONDS", 0.01)
    for count, expected_header in (
        (AsyncMock(return_value=ListTotal(7, capped=False)), "7"),
        (AsyncMock(side_effect=statement_timeout_error()), None),
        (AsyncMock(side_effect=_never_returns), None),
    ):
        monkeypatch.setattr(
            agent_protocol.app,
            "DATABASE",
            SimpleNamespace(workflow_runs=SimpleNamespace(count_workflow_runs_for_workflow_permanent_id=count)),
        )
        http_response = Response()
        response = await handler(
            http_response,
            workflow_id="wpid_123",
            page=2,
            page_size=5,
            search_key="login",
            error_code="LOGIN_FAILED",
            current_org=SimpleNamespace(organization_id="org_123"),
            include_total=True,
            **extra_kwargs,
        )
        assert response == []
        assert http_response.headers.get("X-Total-Count") == expected_header
        assert "X-Total-Count-Capped" not in http_response.headers


@pytest.mark.asyncio
async def test_get_workflow_runs_by_id_rejects_unindexed_search_beyond_result_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_service = SimpleNamespace(
        get_workflow_runs_for_workflow_permanent_id=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_service)
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.get_workflow_runs_by_id(
            Response(),
            workflow_id="wpid_123",
            page=11,
            page_size=100,
            search_key="free-text-term",
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert exc_info.value.status_code == 400
    assert "first 1,000 results" in exc_info.value.detail
    mock_service.get_workflow_runs_for_workflow_permanent_id.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("indexed_search", "expected_status", "expected_detail_fragment"),
    [
        (False, 400, "created_at_start"),
        (True, 503, "retry shortly"),
    ],
)
async def test_get_workflow_runs_by_id_reports_a_cancelled_search_as_a_typed_error(
    monkeypatch: pytest.MonkeyPatch,
    indexed_search: bool,
    expected_status: int,
    expected_detail_fragment: str,
) -> None:
    # A workflow's own runs list carries the same unindexed search arms as the global list, so its
    # cancelled search is the caller's to narrow rather than a 500 on an interactive list.
    cancelled = RunsListSearchCanceled(indexed_search=indexed_search, statement_timeout_seconds=30)
    mock_service = SimpleNamespace(
        get_workflow_runs_for_workflow_permanent_id=AsyncMock(side_effect=cancelled),
    )
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_service)
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.get_workflow_runs_by_id(
            Response(),
            workflow_id="wpid_123",
            page=1,
            page_size=10,
            search_key="a-search-term",
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert exc_info.value.status_code == expected_status
    assert expected_detail_fragment in exc_info.value.detail

    if not indexed_search:
        # A filter with no search term times out the same way but is not told to change its search.
        with pytest.raises(HTTPException) as exc_info:
            await agent_protocol.get_workflow_runs_by_id(
                Response(),
                workflow_id="wpid_123",
                page=1,
                page_size=10,
                search_key=None,
                min_duration_ms=60_000,
                current_org=SimpleNamespace(organization_id="org_123"),
            )
        assert exc_info.value.status_code == 400
        assert "run list filter" in exc_info.value.detail
        assert "Free-text" not in exc_info.value.detail


_ORG_RUNS_NOW = datetime(2026, 10, 19, 12, 0, 0)
_ORG_RUNS_DEFAULT_START = datetime(2026, 9, 19, 12, 0, 0)
_EXPLICIT_START = datetime(2026, 1, 1, tzinfo=UTC)
_EXPLICIT_END = datetime(2026, 2, 1, tzinfo=UTC)
_EXPLICIT_END_PLUS_TWO = datetime(2026, 2, 1, 2, 0, tzinfo=timezone(timedelta(hours=2)))
_END_ONLY_DEFAULT_START = datetime(2026, 1, 2, 0, 0, 0)


def _org_runs_service(monkeypatch: pytest.MonkeyPatch, **service_kwargs: Any) -> SimpleNamespace:
    mock_service = SimpleNamespace(get_workflow_runs=AsyncMock(**service_kwargs))
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_service)
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol, "naive_utc_now", lambda: _ORG_RUNS_NOW, raising=False)
    return mock_service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search_key", "created_at_start", "created_at_end", "expected_start", "expected_end"),
    [
        # Unindexed free text without a date range is bounded to the last 30 days.
        ("login", None, None, _ORG_RUNS_DEFAULT_START, None),
        ("wr_12345678901234567", None, None, _ORG_RUNS_DEFAULT_START, None),
        ("cred_123456789", None, None, _ORG_RUNS_DEFAULT_START, None),
        # Complete browser, run and task identifiers resolve through an indexed lookup and keep the full history.
        ("bp_123456789", None, None, None, None),
        ("pbs_123456789", None, None, None, None),
        ("wr_123456789012345678", None, None, None, None),
        ("tsk_123456789012345678", None, None, None, None),
        # A listing without a search term is unchanged.
        (None, None, None, None, None),
        ("", None, None, None, None),
        # A caller-supplied start replaces the default, unclamped.
        ("login", _EXPLICIT_START, None, _EXPLICIT_START, None),
        ("login", _EXPLICIT_START, _EXPLICIT_END, _EXPLICIT_START, _EXPLICIT_END),
        # Without a start, the default window ends at the caller's end, normalized to naive UTC.
        ("login", None, _EXPLICIT_END, _END_ONLY_DEFAULT_START, _EXPLICIT_END),
        ("login", None, _EXPLICIT_END_PLUS_TWO, _END_ONLY_DEFAULT_START, _EXPLICIT_END_PLUS_TWO),
        # An end too early to subtract the window from floors the start instead of overflowing.
        ("login", None, datetime(1, 1, 1), datetime.min, datetime(1, 1, 1)),
        # Explicit bounds also narrow listings and indexed searches.
        (None, _EXPLICIT_START, _EXPLICIT_END, _EXPLICIT_START, _EXPLICIT_END),
        ("bp_123456789", None, _EXPLICIT_END, None, _EXPLICIT_END),
        ("wr_123456789012345678", _EXPLICIT_START, _EXPLICIT_END, _EXPLICIT_START, _EXPLICIT_END),
        ("tsk_123456789012345678", None, _EXPLICIT_END, None, _EXPLICIT_END),
    ],
)
async def test_get_workflow_runs_bounds_free_text_search_without_a_start_to_a_default_window(
    monkeypatch: pytest.MonkeyPatch,
    search_key: str | None,
    created_at_start: datetime | None,
    created_at_end: datetime | None,
    expected_start: datetime | None,
    expected_end: datetime | None,
) -> None:
    mock_service = _org_runs_service(monkeypatch, return_value=[])

    response = await agent_protocol.get_workflow_runs(
        page=2,
        page_size=5,
        status=[WorkflowRunStatus.failed],
        search_key=search_key,
        error_code="LOGIN_FAILED",
        created_at_start=created_at_start,
        created_at_end=created_at_end,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert response == []
    mock_service.get_workflow_runs.assert_awaited_once_with(
        organization_id="org_123",
        page=2,
        page_size=5,
        status=[WorkflowRunStatus.failed],
        search_key=search_key,
        error_code="LOGIN_FAILED",
        created_at_start=expected_start,
        created_at_end=expected_end,
        project_status_for_reads=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_at_start", "created_at_end", "expected_filters", "expected_default_window_applied"),
    [
        (None, None, ["search_key"], True),
        (None, _EXPLICIT_END, ["created_at_end", "search_key"], True),
        (_EXPLICIT_START, None, ["created_at_start", "search_key"], False),
    ],
)
async def test_get_workflow_runs_timeout_advises_a_narrower_date_range(
    monkeypatch: pytest.MonkeyPatch,
    created_at_start: datetime | None,
    created_at_end: datetime | None,
    expected_filters: list[str],
    expected_default_window_applied: bool,
) -> None:
    cancelled = RunsListSearchCanceled(indexed_search=False, statement_timeout_seconds=30)
    _org_runs_service(monkeypatch, side_effect=cancelled)

    with capture_logs() as logs, pytest.raises(HTTPException) as exc_info:
        await agent_protocol.get_workflow_runs(
            page=1,
            page_size=5,
            status=None,
            search_key="a-search-term",
            error_code=None,
            created_at_start=created_at_start,
            created_at_end=created_at_end,
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert exc_info.value.status_code == 400
    assert "created_at_start" in exc_info.value.detail
    assert "30 days" in exc_info.value.detail
    timeout_logs = [log for log in logs if log["event"] == "runs_list_statement_timeout"]
    assert len(timeout_logs) == 1
    # Filter names only: the default window is reported separately so it is not mistaken for a caller filter.
    assert timeout_logs[0]["filters"] == expected_filters
    assert timeout_logs[0]["default_window_applied"] is expected_default_window_applied
    assert "a-search-term" not in str(timeout_logs[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/workflows/runs", "/v1/agents/runs", "/api/v1/workflows/runs"])
async def test_org_runs_routes_parse_created_at_bounds(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    mock_service = _org_runs_service(monkeypatch, return_value=[])
    fastapi_app = shared_route_app(monkeypatch)
    register_agent_route_aliases(fastapi_app)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = lambda: SimpleNamespace(
        organization_id="org_123"
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test") as client:
        response = await client.get(
            path,
            params={
                "search_key": "login",
                "created_at_start": "2026-01-01T02:00:00+02:00",
                "created_at_end": "2026-02-01T00:00:00Z",
            },
        )

    assert response.status_code == 200, response.text
    kwargs = mock_service.get_workflow_runs.await_args.kwargs
    assert kwargs["created_at_start"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert kwargs["created_at_end"] == datetime(2026, 2, 1, tzinfo=UTC)


def test_org_runs_openapi_documents_the_default_search_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi_app = shared_route_app(monkeypatch)
    register_agent_route_aliases(fastapi_app)
    operation = fastapi_app.openapi()["paths"]["/v1/agents/runs"]["get"]

    assert {"created_at_start", "created_at_end"} <= {parameter["name"] for parameter in operation["parameters"]}
    assert "30 days" in operation["description"]
    assert "created_at_end" in operation["description"]


@pytest.mark.asyncio
async def test_workflow_service_forwards_created_at_bounds_to_the_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = SimpleNamespace(get_workflow_runs=AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_protocol.app, "DATABASE", SimpleNamespace(workflow_runs=repository), raising=False)

    await WorkflowService().get_workflow_runs(
        organization_id="org_123",
        search_key="login",
        created_at_start=_EXPLICIT_START,
        created_at_end=_EXPLICIT_END,
    )

    assert repository.get_workflow_runs.await_args.kwargs["created_at_start"] == _EXPLICIT_START
    assert repository.get_workflow_runs.await_args.kwargs["created_at_end"] == _EXPLICIT_END


@pytest.mark.parametrize(
    (
        "original_trigger_type",
        "x_user_agent",
        "expected_trigger",
        "guarded_retry",
        "strict_execution_available",
        "clear_browser_resources",
        "expected_error",
    ),
    [
        (
            WorkflowRunTriggerType.seo_recipe_submit,
            None,
            WorkflowRunTriggerType.seo_recipe_submit,
            False,
            False,
            False,
            None,
        ),
        (WorkflowRunTriggerType.api, None, WorkflowRunTriggerType.api, False, False, False, None),
        (
            WorkflowRunTriggerType.api,
            SKYVERN_UI_USER_AGENT,
            WorkflowRunTriggerType.manual,
            False,
            False,
            False,
            None,
        ),
        (
            WorkflowRunTriggerType.api,
            SKYVERN_MCP_USER_AGENT,
            WorkflowRunTriggerType.mcp,
            False,
            False,
            False,
            None,
        ),
        (
            WorkflowRunTriggerType.job_recipe_apply,
            None,
            WorkflowRunTriggerType.job_recipe_apply,
            False,
            False,
            False,
            None,
        ),
        (
            WorkflowRunTriggerType.job_recipe_extract,
            None,
            WorkflowRunTriggerType.job_recipe_extract,
            False,
            False,
            False,
            None,
        ),
        (
            WorkflowRunTriggerType.api,
            None,
            WorkflowRunTriggerType.api,
            True,
            True,
            False,
            (400, "fresh local"),
        ),
        (WorkflowRunTriggerType.api, None, WorkflowRunTriggerType.api, True, True, True, None),
        (
            WorkflowRunTriggerType.api,
            None,
            WorkflowRunTriggerType.api,
            True,
            False,
            True,
            (501, "not supported"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_retry_workflow_run_preserves_recipe_trigger_and_derives_ordinary_trigger(
    monkeypatch: pytest.MonkeyPatch,
    original_trigger_type: WorkflowRunTriggerType,
    x_user_agent: str | None,
    expected_trigger: WorkflowRunTriggerType,
    guarded_retry: bool,
    strict_execution_available: bool,
    clear_browser_resources: bool,
    expected_error: tuple[int, str] | None,
) -> None:
    created_at = datetime(2026, 4, 1, tzinfo=timezone.utc)
    browser_session_id = None if clear_browser_resources else "pbs_123"
    browser_profile_id = None if clear_browser_resources else "bprof_123"
    browser_address = None if clear_browser_resources else "http://127.0.0.1:9222"
    parent_workflow_run_id = "wr_parent" if clear_browser_resources else None
    original_run = SimpleNamespace(
        workflow_run_id="wr_original",
        workflow_id="wf_original",
        workflow_permanent_id="wpid_123",
        status=WorkflowRunStatus.failed,
        proxy_location=None,
        webhook_callback_url="https://example.com/webhook",
        totp_verification_url="https://example.com/totp",
        totp_identifier="account@example.com",
        browser_session_id=browser_session_id,
        browser_profile_id=browser_profile_id,
        browser_seed_source=None,
        start_fresh_browser=None,
        reuse_browser_session=None,
        max_screenshot_scrolls=3,
        max_elapsed_time_minutes=None,
        extra_http_headers={"X-Test": "1"},
        cdp_connect_headers={"X-CDP-Auth": "secret"},
        browser_address=browser_address,
        run_with="code",
        ai_fallback=True,
        debug_session_id=None,
        code_gen=None,
        ignore_inherited_workflow_system_prompt=True,
        trigger_type=original_trigger_type,
        otp_request_id=None,
        parent_workflow_run_id=parent_workflow_run_id,
    )
    # A guarded retry creates a marked run, stored as running before it starts.
    retried_status = WorkflowRunStatus.running if guarded_retry else WorkflowRunStatus.created
    retried_run = SimpleNamespace(
        workflow_run_id="wr_retry",
        workflow_id="wf_original",
        status=retried_status,
        status_for_reads=workflow_run_status_for_reads(
            status=retried_status,
            otp_request_id="otpr_retry" if guarded_retry else None,
            started_at=None,
        ),
        failure_reason=None,
        created_at=created_at,
        modified_at=created_at,
        browser_session_id="pbs_123",
        start_fresh_browser=None,
        reuse_browser_session=None,
        browser_profile_id="bprof_123",
        browser_seed_source=None,
        browser_settings_receipt=None,
        run_with="code",
        ai_fallback=True,
    )

    mock_workflow_runs = SimpleNamespace(
        get_workflow_run=AsyncMock(return_value=original_run),
        get_workflow_run_parameters=AsyncMock(
            return_value=[(SimpleNamespace(key="customer"), SimpleNamespace(value="acme"))]
        ),
    )
    mock_tags = SimpleNamespace(
        get_active_grouped_tags_for_run=AsyncMock(
            return_value={"env": "prod", "skyvern.platform": "example-platform", "skyvern.event_inputs": "customer"}
        )
    )
    mock_debug = SimpleNamespace(has_block_run_for_workflow_run=AsyncMock(return_value=False))
    mock_database = SimpleNamespace(workflow_runs=mock_workflow_runs, debug=mock_debug, tags=mock_tags)
    mock_workflow_service = SimpleNamespace(
        get_workflow=AsyncMock(
            return_value=SimpleNamespace(version=7, title="Original workflow title", organization_id="org_123")
        ),
    )
    mock_rate_limiter = SimpleNamespace(rate_limit_submit_run=AsyncMock())
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_workflow_service)
    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(app_instance, "RATE_LIMITER", mock_rate_limiter, raising=False)
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol.skyvern_context, "ensure_context", lambda: SimpleNamespace(request_id="req_123"))
    mock_agent_function = SimpleNamespace(
        get_workflow_run_retry_refusal=AsyncMock(return_value=None),
        is_block_scoped_workflow_run=AsyncMock(return_value=False),
        browser_session_ids_authorized_for_connect=AsyncMock(
            return_value={browser_session_id} if browser_session_id is not None else set()
        ),
        should_redact_unresolved_browser_session_address=AsyncMock(return_value=False),
        strict_otp_execution_available=lambda: strict_execution_available,
        on_run_created=AsyncMock(),
    )
    monkeypatch.setattr(app_instance, "AGENT_FUNCTION", mock_agent_function, raising=False)

    mock_permission_checker = SimpleNamespace(check=AsyncMock())
    monkeypatch.setattr(
        agent_protocol.PermissionCheckerFactory,
        "get_instance",
        lambda: mock_permission_checker,
    )

    run_workflow_mock = AsyncMock(return_value=retried_run)
    if expected_error is not None and expected_error[0] == 501:
        run_workflow_mock.side_effect = AssertionError("unsupported strict retry reached run_workflow")
    monkeypatch.setattr(agent_protocol.workflow_service, "run_workflow", run_workflow_mock)

    caller = _caller()
    request = (
        matched_route_request("/v1/otp-bound/workflows/runs/{workflow_run_id}/retry", otp_bound=True)
        if guarded_retry
        else SimpleNamespace()
    )
    if expected_error is not None:
        expected_status, expected_detail = expected_error
        with pytest.raises(HTTPException, match=expected_detail) as exc_info:
            await agent_protocol.retry_workflow_run(
                request=request,
                background_tasks=BackgroundTasks(),
                workflow_run_id="wr_original",
                otp_request_id="otpr_retry",
                caller=caller,
                x_api_key="api-key",
                x_max_steps_override=10,
                x_user_agent=x_user_agent,
            )
        assert exc_info.value.status_code == expected_status
        return

    response = await agent_protocol.retry_workflow_run(
        request=request,
        background_tasks=BackgroundTasks(),
        workflow_run_id="wr_original",
        otp_request_id="otpr_retry" if guarded_retry else None,
        caller=caller,
        x_api_key="api-key",
        x_max_steps_override=10,
        x_user_agent=x_user_agent,
    )

    mock_workflow_runs.get_workflow_run.assert_awaited_once_with(
        workflow_run_id="wr_original",
        organization_id="org_123",
    )
    mock_debug.has_block_run_for_workflow_run.assert_awaited_once_with(
        organization_id="org_123",
        workflow_run_id="wr_original",
    )
    mock_agent_function.is_block_scoped_workflow_run.assert_awaited_once_with(original_run)
    mock_permission_checker.check.assert_awaited_once_with(
        caller.organization,
        browser_session_id=browser_session_id,
    )
    mock_rate_limiter.rate_limit_submit_run.assert_awaited_once_with("org_123")
    mock_workflow_service.get_workflow.assert_awaited_once_with(
        workflow_id="wf_original",
        organization_id=None,
    )
    mock_workflow_runs.get_workflow_run_parameters.assert_awaited_once_with(
        workflow_run_id="wr_original",
    )
    mock_tags.get_active_grouped_tags_for_run.assert_awaited_once_with(
        workflow_run_id="wr_original",
        organization_id="org_123",
    )

    run_workflow_mock.assert_awaited_once()
    call_kwargs = run_workflow_mock.call_args.kwargs
    assert call_kwargs["workflow_id"] == "wpid_123"
    assert call_kwargs["template"] is False
    assert call_kwargs["version"] == 7
    assert call_kwargs["max_steps"] == 10
    assert call_kwargs["api_key"] == "api-key"
    assert call_kwargs["request_id"] == "req_123"
    assert call_kwargs["trigger_type"] == expected_trigger
    assert call_kwargs["ignore_inherited_workflow_system_prompt"] is True
    assert call_kwargs["tag_write_context"].caller_id == "user_123"
    assert call_kwargs["tag_write_context"].source == TagSource.MANUAL
    assert call_kwargs["tag_write_context"].caller_type == CallerType.USER
    assert isinstance(call_kwargs["workflow_request"], WorkflowRequestBody)
    assert call_kwargs["workflow_request"].data == {"customer": "acme"}
    assert call_kwargs["workflow_request"].webhook_callback_url == "https://example.com/webhook"
    assert call_kwargs["workflow_request"].totp_verification_url == "https://example.com/totp"
    assert call_kwargs["workflow_request"].totp_identifier == "account@example.com"
    assert call_kwargs["workflow_request"].browser_session_id == browser_session_id
    assert call_kwargs["workflow_request"].browser_profile_id == browser_profile_id
    assert call_kwargs["workflow_request"].max_screenshot_scrolls == 3
    assert call_kwargs["workflow_request"].extra_http_headers == {"X-Test": "1"}
    assert call_kwargs["workflow_request"].cdp_connect_headers == {"X-CDP-Auth": "secret"}
    assert call_kwargs["workflow_request"].browser_address == browser_address
    assert call_kwargs["workflow_request"].run_with == "code"
    assert call_kwargs["workflow_request"].ai_fallback is True
    assert call_kwargs["workflow_request"].run_metadata == {"env": "prod"}
    # A parent run can have read an input on a page.
    assert call_kwargs["event_inputs"] == ("every-input" if parent_workflow_run_id else "customer")

    assert response.run_id == "wr_retry"
    assert response.status == ("queued" if guarded_retry else "created")
    assert response.run_id != original_run.workflow_run_id
    assert response.run_request is not None
    assert response.run_request.workflow_id == "wpid_123"
    assert response.run_request.title == "Original workflow title"
    assert response.run_request.parameters == {"customer": "acme"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("legacy_strict_root", "has_block_run"),
    [(False, True), (True, False)],
    ids=["database-block", "legacy-process-strict-root"],
)
async def test_retry_workflow_run_rejects_block_scoped_run(
    monkeypatch: pytest.MonkeyPatch,
    legacy_strict_root: bool,
    has_block_run: bool,
) -> None:
    debug_reads = 0
    dispatches = 0

    async def has_block_run_for_workflow_run(**_: object) -> bool:
        nonlocal debug_reads
        debug_reads += 1
        return has_block_run

    async def get_workflow_run_retry_refusal(_: object) -> None:
        return None

    async def is_block_scoped_workflow_run(workflow_run: SimpleNamespace) -> bool:
        if not legacy_strict_root:
            return False
        # This is the base-version CloudAgentFunction check. That process cannot
        # see otp_request_id, but it can see the persisted tri-state code_gen field.
        return workflow_run.debug_session_id is not None or workflow_run.code_gen is not None

    async def run_workflow(**_: object) -> None:
        nonlocal dispatches
        dispatches += 1
        pytest.fail("a mixed-version retry must not create or dispatch an unmarked run")

    mock_debug = SimpleNamespace(has_block_run_for_workflow_run=has_block_run_for_workflow_run)
    mock_workflow_runs = SimpleNamespace(
        get_workflow_run=AsyncMock(
            return_value=SimpleNamespace(
                workflow_run_id="wr_block",
                otp_request_id=None,
                status=WorkflowRunStatus.failed,
                debug_session_id=None,
                code_gen=False if legacy_strict_root else None,
            )
        )
    )
    monkeypatch.setattr(
        agent_protocol.app,
        "DATABASE",
        SimpleNamespace(workflow_runs=mock_workflow_runs, debug=mock_debug),
    )
    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(
        app_instance,
        "AGENT_FUNCTION",
        SimpleNamespace(
            get_workflow_run_retry_refusal=get_workflow_run_retry_refusal,
            is_block_scoped_workflow_run=is_block_scoped_workflow_run,
        ),
        raising=False,
    )
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol.workflow_service, "run_workflow", run_workflow)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.retry_workflow_run(
            request=SimpleNamespace(),
            background_tasks=BackgroundTasks(),
            workflow_run_id="wr_block",
            caller=_caller(),
            x_api_key=None,
            x_max_steps_override=None,
            x_user_agent=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Block-scoped workflow runs cannot be retried with this endpoint"
    assert debug_reads == (0 if legacy_strict_root else 1)
    assert dispatches == 0


@pytest.mark.asyncio
async def test_retry_workflow_run_replays_template_runs_as_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 4, 1, tzinfo=timezone.utc)
    original_run = SimpleNamespace(
        workflow_run_id="wr_template",
        otp_request_id=None,
        workflow_id="wf_template",
        workflow_permanent_id="wpid_template",
        status=WorkflowRunStatus.completed,
        proxy_location=None,
        webhook_callback_url=None,
        totp_verification_url=None,
        totp_identifier=None,
        browser_session_id=None,
        browser_profile_id=None,
        browser_seed_source=None,
        start_fresh_browser=None,
        reuse_browser_session=None,
        max_screenshot_scrolls=None,
        max_elapsed_time_minutes=None,
        extra_http_headers=None,
        cdp_connect_headers=None,
        browser_address=None,
        run_with=None,
        ai_fallback=None,
        debug_session_id=None,
        code_gen=None,
        ignore_inherited_workflow_system_prompt=False,
        parent_workflow_run_id=None,
    )
    retried_run = SimpleNamespace(
        workflow_run_id="wr_template_retry",
        workflow_id="wf_template",
        status=WorkflowRunStatus.created,
        status_for_reads=WorkflowRunStatus.created,
        failure_reason=None,
        created_at=now,
        modified_at=now,
        browser_session_id=None,
        start_fresh_browser=None,
        reuse_browser_session=None,
        browser_profile_id=None,
        browser_seed_source=None,
        browser_settings_receipt=None,
        run_with=None,
        ai_fallback=None,
    )
    mock_workflow_runs = SimpleNamespace(
        get_workflow_run=AsyncMock(return_value=original_run),
        get_workflow_run_parameters=AsyncMock(return_value=[]),
    )
    mock_debug = SimpleNamespace(has_block_run_for_workflow_run=AsyncMock(return_value=False))
    mock_tags = SimpleNamespace(get_active_grouped_tags_for_run=AsyncMock(side_effect=RuntimeError("tags unavailable")))
    mock_database = SimpleNamespace(workflow_runs=mock_workflow_runs, debug=mock_debug, tags=mock_tags)
    mock_workflow_service = SimpleNamespace(
        get_workflow=AsyncMock(
            return_value=SimpleNamespace(version=3, title="Template title", organization_id="template_org")
        ),
    )
    mock_rate_limiter = SimpleNamespace(rate_limit_submit_run=AsyncMock())
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_workflow_service)
    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(app_instance, "RATE_LIMITER", mock_rate_limiter, raising=False)
    monkeypatch.setattr(
        app_instance,
        "AGENT_FUNCTION",
        SimpleNamespace(
            get_workflow_run_retry_refusal=AsyncMock(return_value=None),
            is_block_scoped_workflow_run=AsyncMock(return_value=False),
            on_run_created=AsyncMock(),
        ),
        raising=False,
    )
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol.skyvern_context, "ensure_context", lambda: SimpleNamespace(request_id="req_123"))
    monkeypatch.setattr(
        agent_protocol.PermissionCheckerFactory,
        "get_instance",
        lambda: SimpleNamespace(check=AsyncMock()),
    )

    run_workflow_mock = AsyncMock(return_value=retried_run)
    monkeypatch.setattr(agent_protocol.workflow_service, "run_workflow", run_workflow_mock)

    await agent_protocol.retry_workflow_run(
        request=SimpleNamespace(),
        background_tasks=BackgroundTasks(),
        workflow_run_id="wr_template",
        caller=_caller(),
        x_api_key=None,
        x_max_steps_override=None,
        x_user_agent=None,
    )

    run_workflow_mock.assert_awaited_once()
    assert run_workflow_mock.call_args.kwargs["template"] is True
    assert run_workflow_mock.call_args.kwargs["version"] == 3
    assert run_workflow_mock.call_args.kwargs["ignore_inherited_workflow_system_prompt"] is False
    call_kwargs = run_workflow_mock.call_args.kwargs
    assert call_kwargs["workflow_request"].run_metadata is None
    assert call_kwargs["event_inputs"] == "every-input"
    assert run_workflow_mock.call_args.kwargs["tag_write_context"].caller_id == "user_123"
    mock_workflow_service.get_workflow.assert_awaited_once_with(
        workflow_id="wf_template",
        organization_id=None,
    )
    mock_workflow_runs.get_workflow_run_parameters.assert_awaited_once_with(
        workflow_run_id="wr_template",
    )
    app_instance.AGENT_FUNCTION.is_block_scoped_workflow_run.assert_awaited_once_with(original_run)


@pytest.mark.asyncio
async def test_retry_workflow_run_rejects_missing_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    original_run = SimpleNamespace(
        workflow_run_id="wr_missing_workflow",
        otp_request_id=None,
        workflow_id="wf_missing",
        workflow_permanent_id="wpid_missing",
        status=WorkflowRunStatus.failed,
        browser_session_id=None,
        debug_session_id=None,
        code_gen=None,
    )
    mock_database = SimpleNamespace(
        workflow_runs=SimpleNamespace(
            get_workflow_run=AsyncMock(return_value=original_run),
            get_workflow_run_parameters=AsyncMock(),
        ),
        debug=SimpleNamespace(has_block_run_for_workflow_run=AsyncMock(return_value=False)),
    )
    mock_workflow_service = SimpleNamespace(
        get_workflow=AsyncMock(side_effect=WorkflowNotFound(workflow_id="wf_missing")),
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", mock_database)
    monkeypatch.setattr(agent_protocol.app, "WORKFLOW_SERVICE", mock_workflow_service)
    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(
        app_instance,
        "AGENT_FUNCTION",
        SimpleNamespace(
            get_workflow_run_retry_refusal=AsyncMock(return_value=None),
            is_block_scoped_workflow_run=AsyncMock(return_value=False),
        ),
        raising=False,
    )
    monkeypatch.setattr(
        agent_protocol.PermissionCheckerFactory,
        "get_instance",
        lambda: SimpleNamespace(check=AsyncMock()),
    )
    monkeypatch.setattr(app_instance, "RATE_LIMITER", SimpleNamespace(rate_limit_submit_run=AsyncMock()), raising=False)
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.retry_workflow_run(
            request=SimpleNamespace(),
            background_tasks=BackgroundTasks(),
            workflow_run_id="wr_missing_workflow",
            caller=_caller(),
            x_api_key=None,
            x_max_steps_override=None,
            x_user_agent=None,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Workflow not found for run wr_missing_workflow"
    mock_database.workflow_runs.get_workflow_run_parameters.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "otp_request_id", "route", "retry_otp_request_id", "expected_detail"),
    [
        (WorkflowRunStatus.running, None, None, None, "Only terminal workflow runs can be retried"),
        (WorkflowRunStatus.failed, "otpr_test", None, None, "otp-bound retry endpoint"),
        (
            WorkflowRunStatus.failed,
            None,
            ("/v1/renamed/workflows/runs/{workflow_run_id}/retry", True),
            None,
            "otp_request_id is required on the otp-bound retry endpoint",
        ),
        (
            WorkflowRunStatus.failed,
            None,
            ("/v1/otp-bound/workflows/runs/{workflow_run_id}/retry", False),
            "otpr_new",
            "otp_request_id is accepted only on the otp-bound retry endpoint",
        ),
    ],
)
async def test_retry_workflow_run_rejects_active_run(
    monkeypatch: pytest.MonkeyPatch,
    status: WorkflowRunStatus,
    otp_request_id: str | None,
    route: tuple[str, bool] | None,
    retry_otp_request_id: str | None,
    expected_detail: str,
) -> None:
    mock_workflow_runs = SimpleNamespace(
        get_workflow_run=AsyncMock(
            return_value=SimpleNamespace(
                workflow_run_id="wr_running",
                status=status,
                otp_request_id=otp_request_id,
            )
        )
    )
    monkeypatch.setattr(agent_protocol.app, "DATABASE", SimpleNamespace(workflow_runs=mock_workflow_runs))
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)

    with pytest.raises(HTTPException) as exc_info:
        await agent_protocol.retry_workflow_run(
            request=SimpleNamespace() if route is None else matched_route_request(route[0], otp_bound=route[1]),
            background_tasks=BackgroundTasks(),
            workflow_run_id="wr_running",
            otp_request_id=retry_otp_request_id,
            caller=_caller(),
            x_api_key=None,
            x_max_steps_override=None,
            x_user_agent=None,
        )

    assert exc_info.value.status_code == 400
    assert expected_detail in exc_info.value.detail


def _install_task_route_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    strict_otp_execution_available: bool = True,
) -> AsyncMock:
    on_run_created = AsyncMock()
    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(
        app_instance,
        "RATE_LIMITER",
        SimpleNamespace(rate_limit_submit_run=AsyncMock()),
        raising=False,
    )
    monkeypatch.setattr(
        app_instance,
        "EXPERIMENTATION_PROVIDER",
        SimpleNamespace(is_feature_enabled_cached=AsyncMock(return_value=False)),
        raising=False,
    )
    monkeypatch.setattr(
        app_instance,
        "DATABASE",
        SimpleNamespace(observer=SimpleNamespace(get_task_v2=AsyncMock(return_value=None))),
        raising=False,
    )
    monkeypatch.setattr(
        app_instance,
        "AGENT_FUNCTION",
        SimpleNamespace(
            on_run_created=on_run_created,
            browser_session_ids_authorized_for_connect=AsyncMock(return_value=set()),
            strict_otp_execution_available=lambda: strict_otp_execution_available,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        agent_protocol.PermissionCheckerFactory,
        "get_instance",
        lambda: SimpleNamespace(check=AsyncMock()),
    )
    monkeypatch.setattr(agent_protocol, "_validate_enterprise_gated_task_run_features", AsyncMock())
    monkeypatch.setattr(
        agent_protocol.AsyncExecutorFactory,
        "get_executor",
        lambda: SimpleNamespace(execute_task_v2=AsyncMock()),
    )
    monkeypatch.setattr(agent_protocol.analytics, "capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_protocol, "TaskRunRequest", lambda **kwargs: SimpleNamespace(**kwargs))

    def task_run_response(**kwargs: Any) -> SimpleNamespace:
        kwargs.setdefault("browser_session_id", None)
        kwargs.setdefault("browser_address", None)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(agent_protocol, "TaskRunResponse", task_run_response)
    return on_run_created


def _task_run_request(engine: RunEngine, *, otp_request_id: str | None = None, **kwargs: object) -> TaskRunRequest:
    return TaskRunRequest(
        prompt="Do the task",
        url="https://example.com",
        engine=engine,
        otp_request_id=otp_request_id,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_run_task_v1_uses_resolved_caller_type_with_ui_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    on_run_created = _install_task_route_doubles(monkeypatch)
    created_task = MagicMock(task_id="tsk_v1")
    received_tasks: list[object] = []

    async def run_task_v1(*, task: object, **_: object) -> tuple[MagicMock, RunEngine]:
        received_tasks.append(task)
        return created_task, RunEngine.skyvern_v1

    monkeypatch.setattr(agent_protocol.task_v1_service, "run_task", run_task_v1)
    background_tasks = BackgroundTasks()

    response = await agent_protocol.run_task(
        request=matched_route_request("/v1/otp-bound/run/tasks", otp_bound=True),
        background_tasks=background_tasks,
        run_request=_task_run_request(RunEngine.skyvern_v1, otp_request_id="otpr_test"),
        caller=SimpleNamespace(
            organization=SimpleNamespace(organization_id="org_123", max_steps_per_run=None),
            caller_type=CallerType.API_KEY,
        ),
        x_api_key="api-key",
        x_user_agent=agent_protocol.org_auth_service.SKYVERN_UI_USER_AGENT,
    )

    assert len(background_tasks.tasks) == 1
    assert len(received_tasks) == 1
    assert getattr(received_tasks[0], "otp_request_id", None) == "otpr_test"
    assert response.run_request.otp_request_id == "otpr_test"
    await background_tasks()
    on_run_created.assert_awaited_once_with(
        organization_id="org_123",
        run_id="tsk_v1",
        run_type="task_v1",
        caller_type=CallerType.API_KEY,
    )


@pytest.mark.asyncio
async def test_run_task_v2_schedules_run_created_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    on_run_created = _install_task_route_doubles(monkeypatch)
    task_v2 = MagicMock(observer_cruise_id="tsk_v2", workflow_run_id=None)
    received_markers: list[str | None] = []

    async def initialize_task_v2(*, otp_request_id: str | None = None, **_: object) -> MagicMock:
        received_markers.append(otp_request_id)
        return task_v2

    monkeypatch.setattr(agent_protocol.task_v2_service, "initialize_task_v2", initialize_task_v2)
    background_tasks = BackgroundTasks()

    response = await agent_protocol.run_task(
        request=matched_route_request("/v1/otp-bound/run/tasks", otp_bound=True),
        background_tasks=background_tasks,
        run_request=_task_run_request(RunEngine.skyvern_v2, otp_request_id="otpr_test"),
        caller=SimpleNamespace(
            organization=SimpleNamespace(organization_id="org_123", max_steps_per_run=None),
            caller_type=CallerType.API_KEY,
        ),
        x_api_key="api-key",
    )

    assert len(background_tasks.tasks) == 1
    assert received_markers == ["otpr_test"]
    assert response.run_request.otp_request_id == "otpr_test"
    await background_tasks()
    on_run_created.assert_awaited_once_with(
        organization_id="org_123",
        run_id="tsk_v2",
        run_type="task_v2",
        caller_type=CallerType.API_KEY,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "creation_error", "expected_status"),
    [
        (RunEngine.skyvern_v1, RuntimeError("creation failed"), None),
        (RunEngine.skyvern_v2, RuntimeError("creation failed"), None),
        (
            RunEngine.skyvern_v2,
            OTPRequestAlreadyBoundError(owner_type="workflow_run", owner_id="wr_owner"),
            409,
        ),
    ],
)
async def test_run_task_does_not_schedule_run_created_hook_when_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
    engine: RunEngine,
    creation_error: Exception,
    expected_status: int | None,
) -> None:
    on_run_created = _install_task_route_doubles(monkeypatch)
    monkeypatch.setattr(
        agent_protocol.task_v1_service,
        "run_task",
        AsyncMock(side_effect=creation_error),
    )
    monkeypatch.setattr(
        agent_protocol.task_v2_service,
        "initialize_task_v2",
        AsyncMock(side_effect=creation_error),
    )
    background_tasks = BackgroundTasks()

    expected_error = HTTPException if expected_status is not None else RuntimeError
    with pytest.raises(expected_error, match="already bound|creation failed") as exc_info:
        await agent_protocol.run_task(
            request=SimpleNamespace(),
            background_tasks=background_tasks,
            run_request=_task_run_request(engine),
            caller=SimpleNamespace(
                organization=SimpleNamespace(organization_id="org_123", max_steps_per_run=None),
                caller_type=CallerType.API_KEY,
            ),
            x_api_key="api-key",
        )

    if expected_status is not None:
        assert isinstance(exc_info.value, HTTPException)
        assert exc_info.value.status_code == expected_status

    assert background_tasks.tasks == []
    on_run_created.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "run_kind",
        "path",
        "otp_bound",
        "otp_request_id",
        "resource_kwargs",
        "strict_otp_execution_available",
        "expected_status",
        "expected_detail",
    ),
    [
        ("task_v1", "/v1/run/tasks", False, "otpr_test", {}, True, 400, "otp_request_id"),
        ("task_v1", "/v1/otp-bound/run/tasks", True, None, {}, True, 400, "otp_request_id"),
        (
            "task_v1",
            "/v1/otp-bound/run/tasks",
            True,
            "otpr_test",
            {"browser_session_id": "pbs_existing"},
            True,
            400,
            "fresh local",
        ),
        (
            "task_v1",
            "/v1/otp-bound/run/tasks",
            True,
            "otpr_test",
            {"browser_profile_id": "bp_existing"},
            True,
            400,
            "fresh local",
        ),
        (
            "task_v1",
            "/v1/otp-bound/run/tasks",
            True,
            "otpr_test",
            {"browser_address": "wss://browser.example.test/devtools/browser/id"},
            True,
            400,
            "fresh local",
        ),
        ("task_v1", "/v1/otp-bound/run/tasks", True, "otpr_test", {}, False, 501, "not supported"),
        ("task_v2", "/v1/otp-bound/run/tasks", True, "otpr_test", {}, False, 501, "not supported"),
        ("workflow", "/v1/otp-bound/run/agents", True, "otpr_test", {}, False, 501, "not supported"),
        ("task_v1", "/v1/renamed/run/tasks", True, None, {}, True, 400, "otp_request_id is required"),
        ("task_v1", "/v1/otp-bound/run/tasks", False, "otpr_test", {}, True, 400, "accepted only"),
        *[
            (kind, "/v1/run/tasks", False, None, {"extra_http_headers": {"X-Key": "***"}}, True, 422, "X-Key is masked")
            for kind in ("task_v1", "task_v2")
        ],
    ],
)
async def test_run_task_refuses_ambiguous_strict_admission_before_creation(
    monkeypatch: pytest.MonkeyPatch,
    run_kind: str,
    path: str,
    otp_bound: bool,
    otp_request_id: str | None,
    resource_kwargs: dict[str, object],
    strict_otp_execution_available: bool,
    expected_status: int,
    expected_detail: str,
) -> None:
    _install_task_route_doubles(
        monkeypatch,
        strict_otp_execution_available=strict_otp_execution_available,
    )
    run_task = AsyncMock()
    run_workflow = AsyncMock()
    monkeypatch.setattr(agent_protocol.task_v1_service, "run_task", run_task)
    monkeypatch.setattr(agent_protocol.workflow_service, "run_workflow", run_workflow)
    run_request = _task_run_request(
        RunEngine.skyvern_v2 if run_kind == "task_v2" else RunEngine.skyvern_v1,
        otp_request_id=otp_request_id,
        **resource_kwargs,
    )

    assert getattr(run_request, "otp_request_id", None) == otp_request_id
    with pytest.raises(HTTPException, match=expected_detail) as exc_info:
        if run_kind == "workflow":
            await agent_protocol.run_workflow(
                request=matched_route_request(path, otp_bound=otp_bound),
                background_tasks=BackgroundTasks(),
                workflow_run_request=SimpleNamespace(
                    otp_request_id=otp_request_id, desktop_machine_id=None, **resource_kwargs
                ),
                caller=SimpleNamespace(
                    organization=SimpleNamespace(organization_id="org_123", max_steps_per_run=None),
                    caller_type=CallerType.API_KEY,
                ),
            )
        else:
            await agent_protocol.run_task(
                request=matched_route_request(path, otp_bound=otp_bound),
                background_tasks=BackgroundTasks(),
                run_request=run_request,
                caller=SimpleNamespace(
                    organization=SimpleNamespace(organization_id="org_123", max_steps_per_run=None),
                    caller_type=CallerType.API_KEY,
                ),
                x_api_key="api-key",
            )

    assert exc_info.value.status_code == expected_status
    run_task.assert_not_awaited()
    run_workflow.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_task_routes_schedule_run_created_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    on_run_created = _install_task_route_doubles(monkeypatch, strict_otp_execution_available=False)
    created_task_v1 = SimpleNamespace(task_id="tsk_legacy_v1")
    created_task_v2 = MagicMock(observer_cruise_id="tsk_legacy_v2")
    created_task_v2.model_dump.return_value = {"task_id": "tsk_legacy_v2"}
    monkeypatch.setattr(
        agent_protocol.task_v1_service,
        "run_task",
        AsyncMock(return_value=(created_task_v1, RunEngine.skyvern_v1)),
    )
    monkeypatch.setattr(
        agent_protocol.task_v2_service,
        "initialize_task_v2",
        AsyncMock(return_value=created_task_v2),
    )
    background_tasks = BackgroundTasks()
    organization = SimpleNamespace(organization_id="org_123")
    caller = SimpleNamespace(organization=organization, caller_type=CallerType.API_KEY)
    pathless_request = Request({"type": "http", "method": "POST", "headers": []})

    await agent_protocol.run_task_v1(
        request=pathless_request,
        background_tasks=background_tasks,
        task=MagicMock(url="https://example.com", browser_session_id=None, model=None, otp_request_id=None),
        caller=caller,
        x_api_key="api-key",
        x_max_steps_override=None,
        x_user_agent=None,
    )
    await agent_protocol.run_task_v2(
        request=pathless_request,
        background_tasks=background_tasks,
        caller=caller,
        data=MagicMock(browser_session_id=None, otp_request_id=None),
        x_max_iterations_override=None,
        x_max_steps_override=None,
        x_user_agent=None,
        x_api_key="api-key",
    )
    with pytest.raises(HTTPException, match="X-Key is masked") as masked:
        await agent_protocol.run_task_v2(
            request=pathless_request,
            background_tasks=background_tasks,
            caller=caller,
            data=MagicMock(browser_session_id=None, otp_request_id=None, extra_http_headers={"X-Key": "***"}),
            x_max_iterations_override=None,
            x_max_steps_override=None,
            x_user_agent=None,
            x_api_key="api-key",
        )
    assert masked.value.status_code == 422
    agent_protocol.task_v2_service.initialize_task_v2.side_effect = OTPRequestAlreadyBoundError(
        owner_type="workflow_run", owner_id="wr_owner"
    )
    with pytest.raises(HTTPException, match="already bound") as conflict:
        await agent_protocol.run_task_v2(
            request=pathless_request,
            background_tasks=background_tasks,
            caller=caller,
            data=MagicMock(browser_session_id=None, otp_request_id=None),
            x_max_iterations_override=None,
            x_max_steps_override=None,
            x_user_agent=None,
            x_api_key="api-key",
        )

    assert conflict.value.status_code == 409
    assert len(background_tasks.tasks) == 2
    await background_tasks()
    assert on_run_created.await_args_list == [
        call(
            organization_id="org_123",
            run_id="tsk_legacy_v1",
            run_type=RunType.task_v1,
            caller_type=CallerType.API_KEY,
        ),
        call(
            organization_id="org_123",
            run_id="tsk_legacy_v2",
            run_type=RunType.task_v2,
            caller_type=CallerType.API_KEY,
        ),
    ]


@dataclass
class _CreatorHarness:
    client: httpx.AsyncClient
    db: AgentDB
    current_user: dict[str, str]


@pytest_asyncio.fixture
async def creator_harness(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine
) -> AsyncIterator[_CreatorHarness]:
    db = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    now = datetime.now(UTC)
    organization = Organization(
        organization_id="o_creator", organization_name="Creator Org", created_at=now, modified_at=now
    )
    async with db.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="w_creator",
                workflow_permanent_id="wpid_creator",
                organization_id=organization.organization_id,
                title="Creator Workflow",
                workflow_definition={
                    "blocks": [
                        {
                            "block_type": "goto_url",
                            "label": "navigate",
                            "url": "https://example.com",
                            "output_parameter": {
                                "parameter_type": "output",
                                "key": "navigate_output",
                                "output_parameter_id": "op_creator",
                                "workflow_id": "w_creator",
                                "created_at": "2026-01-01T00:00:00",
                                "modified_at": "2026-01-01T00:00:00",
                            },
                        }
                    ],
                    "parameters": [],
                },
                status="published",
                version=1,
            )
        )
        await session.commit()

    app_instance = object.__getattribute__(agent_protocol.app, "_inst")
    monkeypatch.setattr(app_instance, "DATABASE", db)
    monkeypatch.setattr(app_instance, "WORKFLOW_SERVICE", WorkflowService())
    monkeypatch.setattr(app_instance, "RATE_LIMITER", SimpleNamespace(rate_limit_submit_run=AsyncMock()), raising=False)
    monkeypatch.setattr(
        app_instance,
        "EXPERIMENTATION_PROVIDER",
        SimpleNamespace(is_feature_enabled_cached=AsyncMock(return_value=False)),
        raising=False,
    )
    executor = SimpleNamespace(execute_workflow=AsyncMock(), execute_task_v2=AsyncMock())
    monkeypatch.setattr(AsyncExecutorFactory, "get_executor", lambda: executor)

    current_user = {"id": "user_member"}
    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_caller_context] = lambda: SimpleNamespace(
        organization=organization, caller_id=current_user["id"], caller_type=CallerType.USER
    )
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = lambda: organization
    fastapi_app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: current_user["id"]

    @fastapi_app.middleware("http")
    async def _request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        skyvern_context.set(SkyvernContext(request_id="req_creator"))
        try:
            return await call_next(request)
        finally:
            skyvern_context.reset()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test") as client:
        yield _CreatorHarness(client=client, db=db, current_user=current_user)


async def _list_creators(client: httpx.AsyncClient) -> dict[str, str | None]:
    response = await client.get("/v1/runs")
    assert response.status_code == 200, response.text
    return {row["run_id"]: row["created_by"] for row in response.json()}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "run_id_key"),
    [
        ("/api/v1/workflows/wpid_creator/run", {}, "workflow_run_id"),
        ("/v1/run/agents", {"workflow_id": "wpid_creator"}, "run_id"),
        ("/v1/run/tasks", {"prompt": "Find the pricing page", "engine": "skyvern-2.0"}, "run_id"),
    ],
)
async def test_run_records_creator_and_runs_list_returns_it(
    creator_harness: _CreatorHarness, path: str, body: dict[str, Any], run_id_key: str
) -> None:
    response = await creator_harness.client.post(path, json=body, headers={"x-user-agent": SKYVERN_UI_USER_AGENT})
    assert response.status_code == 200, response.text

    assert await _list_creators(creator_harness.client) == {response.json()[run_id_key]: "user_member"}


@pytest.mark.asyncio
async def test_retry_records_the_retrying_user_as_creator(creator_harness: _CreatorHarness) -> None:
    client = creator_harness.client
    original = await client.post("/api/v1/workflows/wpid_creator/run", json={})
    assert original.status_code == 200, original.text
    original_run_id = original.json()["workflow_run_id"]
    await creator_harness.db.workflow_runs.update_workflow_run(
        workflow_run_id=original_run_id, status=WorkflowRunStatus.failed
    )

    creator_harness.current_user["id"] = "user_retrier"
    retry = await client.post(f"/v1/workflows/runs/{original_run_id}/retry")
    assert retry.status_code == 200, retry.text

    assert await _list_creators(client) == {original_run_id: "user_member", retry.json()["run_id"]: "user_retrier"}
