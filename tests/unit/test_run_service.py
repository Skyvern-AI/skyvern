import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from skyvern.constants import SKYVERN_UI_USER_AGENT
from skyvern.exceptions import SkyvernHTTPException, WorkflowNotFoundForWorkflowRun, WorkflowRunNotFound
from skyvern.forge import app
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.tasks import TaskBase, TaskResponse, TaskStatus
from skyvern.forge.sdk.workflow.models.workflow import (
    Workflow,
    WorkflowDefinition,
    WorkflowRunResponseBase,
    WorkflowRunStartedBy,
    WorkflowRunStatus,
    WorkflowStatus,
)
from skyvern.schemas.runs import (
    RunResponse,
    RunStatus,
    RunType,
    TaskRunResponse,
    WorkflowRunRequest,
    WorkflowRunResponse,
)
from skyvern.services import run_service
from tests.unit.conftest import RUN_GROUP_ORG, RUN_GROUP_WPID, GroupEnv
from tests.unit.force_stub_app import released_session_stub

OWNER_ORG = "o_owner"
OTHER_ORG = "o_other"
RUN_ID = "wr_1"


def _org(organization_id: str) -> Organization:
    now = datetime.now(UTC)
    return Organization(
        organization_id=organization_id, organization_name=organization_id, created_at=now, modified_at=now
    )


class _GatedBuild:
    """Stands in for get_run_response: org-scoped like the DB reads, and parked until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str, bool]] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.status = RunStatus.running
        self.error: Exception | None = None
        self.run_request: WorkflowRunRequest | None = None

    async def __call__(
        self,
        run_id: str,
        organization_id: str | None = None,
        cap_output_values: bool = False,
        need_browser_log: bool = True,
        need_final_screenshot: bool = True,
    ) -> WorkflowRunResponse | None:
        self.calls.append((organization_id, run_id, cap_output_values))
        self.entered.set()
        await self.release.wait()
        if self.error is not None:
            raise self.error
        if organization_id != OWNER_ORG:
            return None
        now = datetime.now(UTC)
        return WorkflowRunResponse(
            run_id=run_id,
            run_type=RunType.workflow_run,
            status=self.status,
            created_at=now,
            modified_at=now,
            run_request=self.run_request,
        )


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> _GatedBuild:
    fake = _GatedBuild()
    monkeypatch.setattr(run_service, "get_run_response", fake)
    monkeypatch.setattr(run_service, "_IN_FLIGHT", {})
    return fake


async def _get(run_id: str = RUN_ID, org: str = OWNER_ORG, user_agent: str | None = None) -> RunResponse:
    return await agent_protocol.get_run(run_id=run_id, current_org=_org(org), x_user_agent=user_agent)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_run_request", [False, True])
async def test_identical_overlapping_polls_share_one_build(
    build: _GatedBuild, monkeypatch: pytest.MonkeyPatch, has_run_request: bool
) -> None:
    address = "wss://browser.example.test/pbs_test"
    if has_run_request:
        build.run_request = WorkflowRunRequest(workflow_id="wpid_1", browser_address=address)
    decisions = iter([set(), {"pbs_test"}])

    async def authorize_connect(principal: object, organization_id: str, browser_session_ids: set[str]) -> set[str]:
        return next(decisions)

    monkeypatch.setattr(app.AGENT_FUNCTION, "browser_session_ids_authorized_for_connect", authorize_connect)

    polls = [asyncio.create_task(_get()) for _ in range(2)]
    await asyncio.wait_for(build.entered.wait(), timeout=5)
    await _settle()
    build.release.set()
    first, second = await asyncio.gather(*polls)

    assert len(build.calls) == 1
    assert first is not second
    if build.run_request is None:
        assert first.run_request is second.run_request is None
    else:
        assert first.run_request is not None
        assert second.run_request is not None
        assert first.run_request is not second.run_request
        assert {first.run_request.browser_address, second.run_request.browser_address} == {None, address}
        assert build.run_request.browser_address == address
    assert run_service._IN_FLIGHT == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        {"run_id": "wr_2"},
        {"user_agent": SKYVERN_UI_USER_AGENT},
    ],
)
async def test_different_run_or_cap_builds_separately(build: _GatedBuild, variant: dict[str, str]) -> None:
    first = asyncio.create_task(_get())
    second = asyncio.create_task(_get(**variant))
    await _settle()
    build.release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert len(build.calls) == 2
    assert first_result.run_id == RUN_ID
    assert second_result.run_id == variant.get("run_id", RUN_ID)


@pytest.mark.asyncio
async def test_other_org_overlapping_poll_gets_404_not_the_shared_payload(build: _GatedBuild) -> None:
    owner = asyncio.create_task(_get())
    await asyncio.wait_for(build.entered.wait(), timeout=5)
    intruder = asyncio.create_task(_get(org=OTHER_ORG))
    await _settle()
    build.release.set()

    assert (await owner).run_id == RUN_ID
    with pytest.raises(HTTPException) as exc_info:
        await intruder
    assert exc_info.value.status_code == 404
    assert [call[0] for call in build.calls] == [OWNER_ORG, OTHER_ORG]


@pytest.mark.asyncio
async def test_build_error_reaches_every_waiter_and_next_poll_rebuilds(build: _GatedBuild) -> None:
    build.error = RuntimeError("db down")
    polls = [asyncio.create_task(_get()) for _ in range(3)]
    await _settle()
    build.release.set()
    results = await asyncio.gather(*polls, return_exceptions=True)

    assert all(isinstance(result, RuntimeError) for result in results)
    assert run_service._IN_FLIGHT == {}

    build.error = None
    assert (await _get()).status == RunStatus.running
    assert len(build.calls) == 2


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_the_shared_build(build: _GatedBuild) -> None:
    leaver = asyncio.create_task(_get())
    stayer = asyncio.create_task(_get())
    await _settle()
    leaver.cancel()
    await _settle()
    build.release.set()

    assert (await stayer).run_id == RUN_ID
    assert leaver.cancelled()
    assert len(build.calls) == 1
    assert run_service._IN_FLIGHT == {}


@pytest.mark.asyncio
async def test_completed_build_is_not_reused_by_the_next_poll(build: _GatedBuild) -> None:
    build.release.set()
    assert (await _get()).status == RunStatus.running
    build.status = RunStatus.completed

    assert (await _get()).status == RunStatus.completed
    assert len(build.calls) == 2


@pytest.mark.asyncio
async def test_poll_after_build_finishes_but_before_cleanup_rebuilds(build: _GatedBuild) -> None:
    async def poll_on_release() -> RunResponse:
        await build.release.wait()
        return await _get()

    first = asyncio.create_task(_get())
    await asyncio.wait_for(build.entered.wait(), timeout=5)
    late = asyncio.create_task(poll_on_release())
    await _settle()
    build.release.set()
    await asyncio.gather(first, late)

    assert len(build.calls) == 2
    assert run_service._IN_FLIGHT == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("navigation_goal", "data_extraction_goal", "expected_prompt"),
    [
        ("book the cheapest flight", None, "book the cheapest flight"),
        (None, "extract the quote price", "extract the quote price"),
        (None, None, ""),
    ],
)
async def test_task_run_response_builds_when_the_task_has_no_navigation_goal(
    monkeypatch: pytest.MonkeyPatch,
    navigation_goal: str | None,
    data_extraction_goal: str | None,
    expected_prompt: str,
) -> None:
    """POST /api/v1/tasks accepts an extraction-only task, so every reader of that run must still build."""
    now = datetime.now(UTC)
    task_response = TaskResponse(
        request=TaskBase(
            url="https://example.test",
            otp_request_id="otpr_response",
            navigation_goal=navigation_goal,
            data_extraction_goal=data_extraction_goal,
        ),
        task_id="tsk_1",
        status=TaskStatus.completed,
        created_at=now,
        modified_at=now,
        browser_session_id="pbs_1",
    )
    monkeypatch.setattr(
        run_service.app,
        "DATABASE",
        SimpleNamespace(
            Session=released_session_stub(),
            tasks=SimpleNamespace(
                get_run=AsyncMock(return_value=SimpleNamespace(run_id="tsk_1", task_run_type=RunType.task_v1))
            ),
        ),
    )
    monkeypatch.setattr(run_service.task_v1_service, "get_task_v1_response", AsyncMock(return_value=task_response))

    run_response = await run_service.get_run_response("tsk_1", organization_id=OWNER_ORG)

    assert isinstance(run_response, TaskRunResponse)
    assert run_response.run_request is not None
    assert run_response.run_request.otp_request_id == "otpr_response"
    assert run_response.run_request.prompt == expected_prompt
    assert run_response.browser_session_id == "pbs_1"


WORKFLOW_ID = "wpid_1"
WORKFLOW_RUN_ROUTES = ["with_workflow_id", "with_workflow", "legacy"]


def _workflow() -> Workflow:
    now = datetime.now(UTC)
    return Workflow(
        workflow_id="w_1",
        organization_id=OWNER_ORG,
        title="Workflow",
        workflow_permanent_id=WORKFLOW_ID,
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_at=now,
        modified_at=now,
        status=WorkflowStatus.published,
    )


@pytest.fixture
def workflow_build(build: _GatedBuild, monkeypatch: pytest.MonkeyPatch) -> _GatedBuild:
    """Parks the workflow-run routes' status build behind the same gate as get_run's."""

    async def build_status(
        workflow_permanent_id: str,
        workflow_run_id: str,
        organization_id: str | None = None,
        cap_output_values: bool = False,
        **_: object,
    ) -> WorkflowRunResponseBase:
        gated = await build(workflow_run_id, organization_id, cap_output_values)
        if gated is None:
            raise WorkflowRunNotFound(workflow_run_id)
        return WorkflowRunResponseBase(
            workflow_id=workflow_permanent_id,
            workflow_run_id=workflow_run_id,
            status=WorkflowRunStatus(gated.status),
            created_at=gated.created_at,
            modified_at=gated.modified_at,
            parameters={},
        )

    async def build_status_by_run_id(workflow_run_id: str, **kwargs: Any) -> WorkflowRunResponseBase:
        return await build_status(WORKFLOW_ID, workflow_run_id, **kwargs)

    async def get_workflow(workflow_run_id: str, organization_id: str | None = None, **_: object) -> Workflow:
        if organization_id != OWNER_ORG:
            raise WorkflowNotFoundForWorkflowRun(workflow_run_id=workflow_run_id)
        return _workflow()

    service = agent_protocol.app.WORKFLOW_SERVICE
    monkeypatch.setattr(service, "build_workflow_run_status_response", build_status)
    monkeypatch.setattr(service, "build_workflow_run_status_response_by_workflow_id", build_status_by_run_id)
    monkeypatch.setattr(service, "get_workflow_by_workflow_run_id", get_workflow)
    monkeypatch.setattr(
        agent_protocol.app.DATABASE.browser_sessions,
        "get_persistent_browser_session_by_runnable_id",
        AsyncMock(return_value=None),
    )
    return build


async def _poll(
    route: str,
    run_id: str = RUN_ID,
    org: str = OWNER_ORG,
    user_agent: str | None = None,
    workflow_id: str = WORKFLOW_ID,
) -> dict[str, Any]:
    current_org = _org(org)
    if route == "with_workflow_id":
        return await agent_protocol.get_workflow_run_with_workflow_id(
            workflow_id=workflow_id, workflow_run_id=run_id, current_org=current_org, x_user_agent=user_agent
        )
    handler = (
        agent_protocol.get_workflow_and_run_from_workflow_run_id
        if route == "with_workflow"
        else agent_protocol.get_workflow_run
    )
    return (await handler(workflow_run_id=run_id, current_org=current_org, x_user_agent=user_agent)).model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", WORKFLOW_RUN_ROUTES)
async def test_workflow_run_route_overlapping_polls_share_one_build(
    workflow_build: _GatedBuild, route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def started_by(organization_id: str, workflow_run_id: str) -> WorkflowRunStartedBy | None:
        return (
            WorkflowRunStartedBy(title="Gmail: New email", detail="Example subject")
            if (organization_id, workflow_run_id) == (OWNER_ORG, RUN_ID)
            else None
        )

    monkeypatch.setattr(run_service.settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False)
    monkeypatch.setattr(app.AGENT_FUNCTION, "workflow_run_started_by", started_by)
    polls = [asyncio.create_task(_poll(route)) for _ in range(20)]
    await asyncio.wait_for(workflow_build.entered.wait(), timeout=5)
    await _settle()
    workflow_build.release.set()
    results = await asyncio.gather(*polls)

    assert len(workflow_build.calls) == 1
    assert results[0]["workflow_run_id"] == RUN_ID
    assert all(result == results[0] for result in results)
    assert run_service._IN_FLIGHT == {}
    if route == "with_workflow":
        assert "started_by" not in results[0]
        monkeypatch.setattr(run_service.settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True)
        assert (await _poll(route))["started_by"] == {"title": "Gmail: New email", "detail": "Example subject"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "variant"),
    [
        *[
            (route, variant)
            for route in WORKFLOW_RUN_ROUTES
            for variant in ({"run_id": "wr_2"}, {"user_agent": SKYVERN_UI_USER_AGENT})
        ],
        ("with_workflow_id", {"workflow_id": "wpid_2"}),
    ],
)
async def test_workflow_run_route_builds_separately_when_an_argument_differs(
    workflow_build: _GatedBuild, route: str, variant: dict[str, str]
) -> None:
    first = asyncio.create_task(_poll(route))
    second = asyncio.create_task(_poll(route, **variant))
    await _settle()
    workflow_build.release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert len(workflow_build.calls) == 2
    assert (first_result["workflow_id"], first_result["workflow_run_id"]) == (WORKFLOW_ID, RUN_ID)
    assert second_result["workflow_id"] == variant.get("workflow_id", WORKFLOW_ID)
    assert second_result["workflow_run_id"] == variant.get("run_id", RUN_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", WORKFLOW_RUN_ROUTES)
async def test_workflow_run_route_other_org_overlapping_poll_gets_404_not_the_shared_payload(
    workflow_build: _GatedBuild, route: str
) -> None:
    owner = asyncio.create_task(_poll(route))
    await asyncio.wait_for(workflow_build.entered.wait(), timeout=5)
    intruder = asyncio.create_task(_poll(route, org=OTHER_ORG))
    await _settle()
    workflow_build.release.set()

    assert (await owner)["workflow_run_id"] == RUN_ID
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await intruder
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_different_routes_polling_one_run_never_share_a_build(workflow_build: _GatedBuild) -> None:
    polls = [asyncio.create_task(_poll(route)) for route in WORKFLOW_RUN_ROUTES]
    run_poll = asyncio.create_task(_get())
    await _settle()
    workflow_build.release.set()
    _, with_workflow, legacy = await asyncio.gather(*polls)

    assert len(workflow_build.calls) == 4
    assert with_workflow["workflow"]["workflow_permanent_id"] == WORKFLOW_ID
    assert "workflow" not in legacy
    assert isinstance(await run_poll, WorkflowRunResponse)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", WORKFLOW_RUN_ROUTES)
async def test_workflow_run_route_sees_a_finished_run_on_the_next_poll(workflow_build: _GatedBuild, route: str) -> None:
    workflow_build.release.set()
    assert (await _poll(route))["status"] == WorkflowRunStatus.running
    workflow_build.status = RunStatus.completed

    assert (await _poll(route))["status"] == WorkflowRunStatus.completed
    assert len(workflow_build.calls) == 2


@pytest.mark.asyncio
async def test_workflow_run_status_build_shares_one_connection_and_holds_none_through_storage(
    run_group_env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = run_group_env.database
    workflow_run = await database.workflow_runs.create_workflow_run(
        workflow_permanent_id=RUN_GROUP_WPID, workflow_id="wf_1", organization_id=RUN_GROUP_ORG
    )
    run_id = workflow_run.workflow_run_id
    await database.tasks.create_task_run(
        task_run_type=RunType.workflow_run, organization_id=RUN_GROUP_ORG, run_id=run_id
    )
    task = await database.tasks.create_task(
        url="https://example.com",
        title=None,
        navigation_goal="log in",
        data_extraction_goal=None,
        navigation_payload=None,
        organization_id=RUN_GROUP_ORG,
        workflow_run_id=run_id,
    )
    for order in (0, 1):
        await database.tasks.create_step(task.task_id, order=order, retry_index=0, organization_id=RUN_GROUP_ORG)

    build: asyncio.Task[RunResponse | None] | None = None
    checkout_tasks: list[asyncio.Task[Any] | None] = []
    holders: dict[int, asyncio.Task[Any] | None] = {}
    held_by_build_at_storage: list[int] = []

    def on_checkout(_dbapi: object, record: object, _proxy: object) -> None:
        checkout_tasks.append(asyncio.current_task())
        holders[id(record)] = asyncio.current_task()

    def on_checkin(_dbapi: object, record: object) -> None:
        holders.pop(id(record), None)

    async def downloaded_files(**_: object) -> list[Any]:
        held_by_build_at_storage.append(sum(holder is build for holder in holders.values()))
        return []

    pool = database.engine.sync_engine.pool
    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    monkeypatch.setattr(app.STORAGE, "get_downloaded_files", downloaded_files)

    build = asyncio.create_task(run_service.get_run_response(run_id, organization_id=RUN_GROUP_ORG))
    response = await build

    assert isinstance(response, WorkflowRunResponse)
    assert (response.run_id, response.step_count) == (run_id, 2)
    assert held_by_build_at_storage == [0]
    # The run lookup, run row, block errors and step counts read on one checkout; batch reads run in their own tasks.
    assert checkout_tasks.count(build) == 1
