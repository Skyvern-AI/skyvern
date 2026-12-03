import asyncio
import contextlib
import hmac
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import timedelta
from hashlib import sha256
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import Executable, Update, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.config import settings
from skyvern.exceptions import (
    GroupAccountsRanSinceReview,
    SkyvernHTTPException,
    WorkflowChangedSinceReview,
    WorkflowPinnedByRunGroup,
)
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.permissions.permission_checkers import PermissionChecker
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.models import (
    WorkflowModel,
    WorkflowRunGroupItemModel,
    WorkflowRunGroupModel,
    WorkflowRunGroupProgressSubscriptionModel,
    WorkflowRunModel,
)
from skyvern.forge.sdk.db.repositories import workflow_run_groups as workflow_run_groups_repository
from skyvern.forge.sdk.db.repositories import workflows as workflows_repository
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.runs import Run
from skyvern.forge.sdk.workflow.models.block import (
    ForLoopBlock,
    HttpRequestBlock,
    WorkflowTriggerBlock,
)
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameter, WorkflowParameterType
from skyvern.forge.sdk.workflow.models.workflow import (
    EMBER_TEST_WORKFLOW_CREATOR,
    Workflow,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowRunStatus,
)
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.workflow_run_groups import (
    DEFAULT_MAX_CONCURRENCY,
    IN_FLIGHT_ITEM_STATES,
    ProgressArmResult,
    ProgressDelivery,
    RunGroupLimits,
    WorkflowRunGroup,
    WorkflowRunGroupCreateRequest,
    WorkflowRunGroupItem,
    WorkflowRunGroupItemOutcome,
    WorkflowRunGroupItemState,
    WorkflowRunGroupStatus,
)
from skyvern.services import workflow_run_group_service as group_service
from tests.unit.conftest import RUN_GROUP_ORG as ORG
from tests.unit.conftest import RUN_GROUP_OTHER_ORG as OTHER_ORG
from tests.unit.conftest import RUN_GROUP_WPID as WPID
from tests.unit.conftest import (
    GroupEnv,
    count_rows,
    make_block_output_parameter,
    run_group_definition,
    run_group_task_block,
)

USER = "user_1"


def _looped_trigger(browser_session_id: str | None = None, wait_for_completion: bool = True) -> ForLoopBlock:
    trigger = WorkflowTriggerBlock(
        label="trigger",
        workflow_permanent_id="wpid_child",
        browser_session_id=browser_session_id,
        wait_for_completion=wait_for_completion,
        output_parameter=make_block_output_parameter("trigger"),
    )
    return ForLoopBlock(label="loop", loop_blocks=[trigger], output_parameter=make_block_output_parameter("loop"))


def _http_block() -> HttpRequestBlock:
    return HttpRequestBlock(
        label="post", url="https://example.com", method="POST", output_parameter=make_block_output_parameter("post")
    )


@pytest.fixture
def env(run_group_env: GroupEnv) -> GroupEnv:
    return run_group_env


@pytest_asyncio.fixture
async def progress_consumers(env: GroupEnv, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[set[asyncio.Task[None]]]:
    consumers: set[asyncio.Task[None]] = set()
    monkeypatch.setattr(group_service, "_progress_consumers", consumers)
    yield consumers
    for consumer in consumers:
        consumer.cancel()
    await asyncio.gather(*consumers, return_exceptions=True)


def _request(
    key: str = "sub-1",
    count: int = 3,
    items: Sequence[Mapping[str, object]] | None = None,
    max_concurrency: int = 1,
) -> WorkflowRunGroupCreateRequest:
    if items is None:
        items = [{"key": f"acct-{i}", "parameters": {"login": "cred_1" if i % 2 else "cred_2"}} for i in range(count)]
    return WorkflowRunGroupCreateRequest.model_validate(
        {"workflow_id": WPID, "submission_key": key, "items": items, "max_concurrency": max_concurrency}
    )


def _set_limits(monkeypatch: pytest.MonkeyPatch, max_items: int, max_concurrency: int) -> AsyncMock:
    limits = AsyncMock(return_value=RunGroupLimits(max_items, max_concurrency))
    monkeypatch.setattr(app.AGENT_FUNCTION, "workflow_run_group_limits", limits)
    return limits


async def _in_flight(database: AgentDB, group_id: str) -> int:
    async with database.Session() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(WorkflowRunGroupItemModel)
            .where(WorkflowRunGroupItemModel.workflow_run_group_id == group_id)
            .where(WorkflowRunGroupItemModel.state.in_([state.value for state in IN_FLIGHT_ITEM_STATES]))
        )
        return int(count or 0)


async def _set_child_status(env: GroupEnv, workflow_run_id: str, status: WorkflowRunStatus) -> None:
    await env.database.workflow_runs.update_workflow_run(workflow_run_id, status=status)


async def _start_nested_run(env: GroupEnv, parent_workflow_run_id: str) -> str:
    nested = await env.database.workflow_runs.create_workflow_run(
        workflow_permanent_id=WPID,
        workflow_id="wf_1",
        organization_id=ORG,
        parent_workflow_run_id=parent_workflow_run_id,
    )
    await _set_child_status(env, nested.workflow_run_id, WorkflowRunStatus.running)
    return nested.workflow_run_id


async def _status(env: GroupEnv, workflow_run_id: str) -> WorkflowRunStatus | None:
    run = await env.database.workflow_runs.get_workflow_run(workflow_run_id)
    return run.status if run else None


async def _age_claims(env: GroupEnv) -> None:
    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunGroupItemModel).values(claimed_at=naive_utc_now() - timedelta(minutes=30))
        )
        await session.commit()


async def _submit(env: GroupEnv, request: WorkflowRunGroupCreateRequest | None = None) -> str:
    response = await group_service.submit_workflow_run_group(env.organization, request or _request())
    return response.workflow_run_group_id


@pytest.mark.asyncio
async def test_submit_preallocates_ids_without_child_rows_then_dispatches_one(env: GroupEnv) -> None:
    items = [{"key": f"acct-{i}", "parameters": {"login": "cred_1"}} for i in range(25)]
    response = await group_service.submit_workflow_run_group(env.organization, _request(items=items))

    run_ids = [item.workflow_run_id for item in response.items]
    assert len(set(run_ids)) == 25
    assert response.workflow_id == "wf_1"
    assert await count_rows(env, WorkflowRunModel) == 0

    await group_service.advance_workflow_run_group(response.workflow_run_group_id)

    assert env.executor.executed == [run_ids[0]]
    child = await env.database.workflow_runs.get_workflow_run(run_ids[0])
    assert child is not None and child.workflow_id == "wf_1" and child.start_fresh_browser is True
    assert await count_rows(env, WorkflowRunModel) == 1
    group = await group_service.get_workflow_run_group(response.workflow_run_group_id, ORG)
    assert [item.workflow_run_id for item in group.items] == run_ids


async def _run_ids(env: GroupEnv, group_id: str) -> list[str]:
    return [item.workflow_run_id for item in await env.database.workflow_run_groups.get_items(group_id)]


async def _states(env: GroupEnv, group_id: str) -> list[WorkflowRunGroupItemState]:
    return [item.state for item in await env.database.workflow_run_groups.get_items(group_id)]


@pytest.mark.asyncio
async def test_next_child_waits_until_the_running_one_is_final(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)

    await asyncio.gather(*(group_service.advance_workflow_run_group(group_id) for _ in range(3)))
    await group_service.recover_workflow_run_groups()

    assert env.executor.executed == [run_ids[0]]
    assert (await _states(env, group_id))[1:] == [WorkflowRunGroupItemState.pending] * 2

    await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)
    assert env.executor.executed == run_ids[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("outside_status", [WorkflowRunStatus.canceled, WorkflowRunStatus.timed_out])
async def test_an_outside_cancel_or_timeout_holds_the_next_child_until_the_worker_can_stop(
    env: GroupEnv, outside_status: WorkflowRunStatus
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    await env.database.workflow_runs.update_workflow_run_if_not_final(run_ids[0], outside_status)

    await group_service.advance_workflow_run_group(group_id)
    assert env.executor.executed == run_ids[:1]

    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.workflow_run_id == run_ids[0])
            .values(finished_at=naive_utc_now() - group_service.CHILD_STOP_SETTLE - timedelta(seconds=1))
        )
        await session.commit()
    await group_service.advance_workflow_run_group(group_id)
    assert env.executor.executed == run_ids[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_credential", ["cred_foreign", "cred_missing"])
async def test_one_bad_credential_rejects_the_whole_group(env: GroupEnv, bad_credential: str) -> None:
    items = [
        {"key": "a", "parameters": {"login": "cred_1"}},
        {"key": "b", "parameters": {"login": bad_credential}},
        {"key": "c", "parameters": {"login": "cred_2"}},
    ]
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await group_service.submit_workflow_run_group(env.organization, _request(items=items))

    assert 400 <= exc_info.value.status_code < 500
    assert await count_rows(env, WorkflowRunGroupModel) == 0
    assert await count_rows(env, WorkflowRunGroupItemModel) == 0
    assert await count_rows(env, WorkflowRunModel) == 0
    assert env.spawned == [] and env.executor.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("count", ["3", "abc"])
async def test_a_mistyped_value_in_any_item_rejects_the_whole_group(env: GroupEnv, count: str) -> None:
    await env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.INTEGER, key="count", default_value=None
    )
    items = [
        {"key": "a", "parameters": {"login": "cred_1", "count": "1"}},
        {"key": "b", "parameters": {"login": "cred_2", "count": count}},
    ]

    if count.isdigit():
        await group_service.submit_workflow_run_group(env.organization, _request(items=items))
        assert await count_rows(env, WorkflowRunGroupItemModel) == 2
        return
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await group_service.submit_workflow_run_group(env.organization, _request(items=items))
    assert exc_info.value.status_code == 400
    assert await count_rows(env, WorkflowRunGroupModel) == 0
    assert await count_rows(env, WorkflowRunGroupItemModel) == 0


@pytest.mark.asyncio
async def test_identical_retry_after_workflow_saves_returns_the_same_group(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with env.database.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="wf_copilot_test",
                workflow_permanent_id=WPID,
                organization_id=ORG,
                title="Workflow",
                version=2,
                created_by=EMBER_TEST_WORKFLOW_CREATOR,
                workflow_definition=run_group_definition(run_group_task_block()),
            )
        )
        await session.commit()
    first = await group_service.submit_workflow_run_group(env.organization, _request())
    assert first.workflow_id == "wf_1"

    async with env.database.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="wf_3",
                workflow_permanent_id=WPID,
                organization_id=ORG,
                title="Workflow",
                version=3,
                workflow_definition=run_group_definition(),
            )
        )
        await session.commit()
    retry = await group_service.submit_workflow_run_group(env.organization, _request())
    monkeypatch.setattr(settings, "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED", False)
    retry_while_disabled = await group_service.submit_workflow_run_group(env.organization, _request())
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await group_service.submit_workflow_run_group(env.organization, _request(key="sub-2"))

    assert retry.workflow_run_group_id == retry_while_disabled.workflow_run_group_id == first.workflow_run_group_id
    assert retry.workflow_id == "wf_1"
    assert [item.workflow_run_id for item in retry.items] == [item.workflow_run_id for item in first.items]
    assert exc_info.value.status_code == 503
    assert await count_rows(env, WorkflowRunGroupModel) == 1
    assert env.limiter.calls == [ORG]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        _request(items=[{"key": "acct-0", "parameters": {"login": "cred_2"}}]),
        _request().model_copy(update={"version": 1}),
    ],
    ids=["items", "version"],
)
async def test_conflicting_input_for_a_submission_key_is_rejected(
    env: GroupEnv, changed: WorkflowRunGroupCreateRequest
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await group_service.submit_workflow_run_group(env.organization, changed)

    assert exc_info.value.status_code == 409
    assert await count_rows(env, WorkflowRunGroupModel) == 1
    assert await _run_ids(env, group_id) == run_ids
    assert len(env.spawned) == 1


@pytest.mark.asyncio
async def test_concurrent_identical_submissions_share_one_group(env: GroupEnv) -> None:
    responses = await asyncio.gather(
        *(group_service.submit_workflow_run_group(env.organization, _request()) for _ in range(3))
    )

    assert len({response.workflow_run_group_id for response in responses}) == 1
    assert len({tuple(item.workflow_run_id for item in response.items) for response in responses}) == 1
    assert await count_rows(env, WorkflowRunGroupModel) == 1
    assert await count_rows(env, WorkflowRunGroupItemModel) == 3


@pytest.mark.asyncio
async def test_concurrent_recoveries_of_a_stale_claim_execute_once(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    assert await env.database.workflow_run_groups.claim_next_item(group_id, "dead-owner") is not None
    await _age_claims(env)

    await asyncio.gather(group_service.recover_workflow_run_groups(), group_service.recover_workflow_run_groups())

    assert env.executor.executed == [run_ids[0]]
    assert await count_rows(env, WorkflowRunModel) == 1


@pytest.mark.asyncio
async def test_slow_owner_cannot_execute_after_recovery_reclaims_its_item(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    group = await env.database.workflow_run_groups.get_group(group_id)
    slow_claim = await env.database.workflow_run_groups.claim_next_item(group_id, "slow-owner")
    assert group is not None and slow_claim is not None
    await _age_claims(env)
    reclaimed = await env.database.workflow_run_groups.reclaim_stale_item(
        group_id, 0, dispatch_token="new-owner", stale_before=naive_utc_now() - group_service.DISPATCH_GRACE
    )
    assert reclaimed is not None

    assert await group_service._dispatch_item(group, slow_claim.item, "slow-owner") is True
    assert env.executor.executed == []

    assert await group_service._dispatch_item(group, reclaimed.item, "new-owner") is True
    assert env.executor.executed == [run_ids[0]]
    assert await count_rows(env, WorkflowRunModel) == 1


@pytest.mark.asyncio
async def test_stale_owner_interrupted_prep_leaves_the_new_owners_child_alone(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    group = await env.database.workflow_run_groups.get_group(group_id)
    stale_claim = await env.database.workflow_run_groups.claim_next_item(group_id, "stale-owner")
    assert group is not None and stale_claim is not None
    await _age_claims(env)
    reclaimed = await env.database.workflow_run_groups.reclaim_stale_item(
        group_id, 0, dispatch_token="new-owner", stale_before=naive_utc_now() - group_service.DISPATCH_GRACE
    )
    assert reclaimed is not None
    create_task_run = env.database.tasks.create_task_run
    status_after_stale_owner: list[WorkflowRunStatus | None] = []

    async def stale_owner_runs_mid_preparation(**kwargs: Any) -> Run:
        if not status_after_stale_owner:
            assert await group_service._dispatch_item(group, stale_claim.item, "stale-owner") is False
            status_after_stale_owner.append(await _status(env, run_ids[0]))
        return await create_task_run(**kwargs)

    monkeypatch.setattr(env.database.tasks, "create_task_run", stale_owner_runs_mid_preparation)

    assert await group_service._dispatch_item(group, reclaimed.item, "new-owner") is True

    assert status_after_stale_owner == [WorkflowRunStatus.created]
    assert env.executor.executed == [run_ids[0]]
    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.dispatched
    assert await count_rows(env, WorkflowRunModel) == 1


@pytest.mark.asyncio
async def test_crash_between_child_row_and_task_run_fails_that_item_and_runs_the_next(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await _leave_item_zero_unstarted(env, group_id, run_ids[0], "dispatching")

    await group_service.recover_workflow_run_groups()

    assert env.executor.executed == [run_ids[1]]
    child = await env.database.workflow_runs.get_workflow_run(run_ids[0])
    assert child is not None and child.status == WorkflowRunStatus.failed
    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert group.items[0].state == WorkflowRunGroupItemState.failed_to_start
    assert group.items[0].outcome == WorkflowRunGroupItemOutcome.failed
    assert await count_rows(env, WorkflowRunModel) == 2


class RefusingPermissionChecker(PermissionChecker):
    async def check(self, organization: Organization, browser_session_id: str | None = None) -> None:
        raise HTTPException(status_code=402, detail="Marketplace subscription is not active")


@pytest.mark.asyncio
async def test_org_refused_after_submit_starts_no_remaining_children(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_id = await _submit(env)
    monkeypatch.setattr(group_service.PermissionCheckerFactory, "get_instance", RefusingPermissionChecker)

    await group_service.advance_workflow_run_group(group_id)

    assert env.executor.executed == []
    assert await _states(env, group_id) == [WorkflowRunGroupItemState.failed_to_start] * 3
    assert await count_rows(env, WorkflowRunModel) == 0


@pytest.mark.asyncio
async def test_failing_an_item_whose_child_was_just_canceled_holds_the_next_item_until_it_settles(
    env: GroupEnv,
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    claimed = await env.database.workflow_run_groups.claim_next_item(group_id, "owner")
    group = await env.database.workflow_run_groups.get_group(group_id)
    assert claimed is not None and group is not None
    async with env.database.Session() as session:
        session.add(
            WorkflowRunModel(
                workflow_run_id=run_ids[0],
                workflow_id="wf_1",
                workflow_permanent_id=WPID,
                organization_id=ORG,
                status=WorkflowRunStatus.canceled.value,
                finished_at=naive_utc_now(),
                start_fresh_browser=True,
            )
        )
        await session.commit()

    assert await group_service._dispatch_item(group, claimed.item, "owner") is False
    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.dispatched
    await group_service.advance_workflow_run_group(group_id)
    assert env.executor.executed == []

    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.workflow_run_id == run_ids[0])
            .values(finished_at=naive_utc_now() - group_service.CHILD_STOP_SETTLE - timedelta(seconds=1))
        )
        await session.commit()
    await group_service.advance_workflow_run_group(group_id)

    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.done
    assert env.executor.executed == run_ids[1:2]


@pytest.mark.asyncio
async def test_an_item_held_before_its_child_existed_is_released_by_the_sweep(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_id = await _submit(env)
    monkeypatch.setattr(group_service.PermissionCheckerFactory, "get_instance", RefusingPermissionChecker)
    finish_item = env.database.workflow_run_groups.finish_item
    crashed: list[bool] = []

    async def crash_once_before_the_release(*args: Any, **kwargs: Any) -> bool:
        if kwargs["state"] == WorkflowRunGroupItemState.failed_to_start and not crashed:
            crashed.append(True)
            raise RuntimeError("process died")
        return await finish_item(*args, **kwargs)

    monkeypatch.setattr(env.database.workflow_run_groups, "finish_item", crash_once_before_the_release)
    with pytest.raises(RuntimeError):
        await group_service.advance_workflow_run_group(group_id)
    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.dispatched

    await _age_claims(env)
    await group_service.recover_workflow_run_groups()

    assert await _states(env, group_id) == [WorkflowRunGroupItemState.failed_to_start] * 3
    group = await env.database.workflow_run_groups.get_group(group_id)
    assert group is not None and group.status == WorkflowRunGroupStatus.finished


@pytest.mark.asyncio
async def test_child_cancel_between_flip_and_queued_write(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)

    async def cancel_group(_: str) -> None:
        await group_service.cancel_workflow_run_group(group_id, ORG)

    env.executor.before_queue = cancel_group
    await group_service.advance_workflow_run_group(group_id)

    assert env.executor.executed == [run_ids[0]]
    assert env.executor.submitted == []
    assert await _status(env, run_ids[0]) == WorkflowRunStatus.canceled
    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert group.status == WorkflowRunGroupStatus.finished
    assert [item.outcome for item in group.items] == [WorkflowRunGroupItemOutcome.canceled] * 3
    assert await count_rows(env, WorkflowRunModel) == 1


@pytest.mark.asyncio
async def test_cancel_between_claim_and_dispatch_never_executes(env: GroupEnv) -> None:
    group_id = await _submit(env)
    group = await env.database.workflow_run_groups.get_group(group_id)
    claimed = await env.database.workflow_run_groups.claim_next_item(group_id, "owner")
    assert group is not None and claimed is not None

    await group_service.cancel_workflow_run_group(group_id, ORG)
    still_in_flight = await group_service._dispatch_item(group, claimed.item, "owner")

    assert still_in_flight is False
    assert env.executor.executed == []
    child = await env.database.workflow_runs.get_workflow_run(claimed.item.workflow_run_id)
    assert child is not None and child.status == WorkflowRunStatus.canceled
    assert await _states(env, group_id) == [WorkflowRunGroupItemState.canceled] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_in_place_edit_of_a_pinned_version_is_refused_until_the_group_finishes(env: GroupEnv, held: bool) -> None:
    group_id = await _submit(env)
    if held:
        await group_service.hold_workflow_run_group(group_id, ORG)

    for edit in (
        {"title": "Edited"},
        {"workflow_definition": WorkflowDefinition(parameters=[], blocks=[run_group_task_block()])},
    ):
        with pytest.raises(WorkflowPinnedByRunGroup) as refused:
            await app.WORKFLOW_SERVICE.update_workflow_definition(workflow_id="wf_1", organization_id=ORG, **edit)
        assert refused.value.status_code == 409
    saved = await env.database.workflows.get_workflow(workflow_id="wf_1", organization_id=ORG)
    assert saved is not None and saved.title == "Workflow"

    await group_service.cancel_workflow_run_group(group_id, ORG)
    await group_service.recover_workflow_run_groups()
    assert (await group_service.get_workflow_run_group(group_id, ORG)).status == WorkflowRunGroupStatus.finished
    edited = await app.WORKFLOW_SERVICE.update_workflow_definition(
        workflow_id="wf_1", organization_id=ORG, title="Edited"
    )
    assert edited.title == "Edited"


@pytest.mark.asyncio
async def test_submit_bound_to_a_reviewed_version_refuses_an_edit_that_landed_after_review(env: GroupEnv) -> None:
    reviewed = await env.database.workflows.get_workflow(workflow_id="wf_1", organization_id=ORG)
    assert reviewed is not None
    await app.WORKFLOW_SERVICE.update_workflow_definition(workflow_id="wf_1", organization_id=ORG, title="Edited")

    with pytest.raises(WorkflowChangedSinceReview) as refused:
        await group_service.submit_workflow_run_group(
            env.organization, _request(), expected_workflow_modified_at=reviewed.modified_at
        )

    assert refused.value.status_code == 409
    assert await count_rows(env, WorkflowRunGroupModel) == 0
    assert env.spawned == []
    current = await env.database.workflows.get_workflow(workflow_id="wf_1", organization_id=ORG)
    assert current is not None
    response = await group_service.submit_workflow_run_group(
        env.organization, _request(), expected_workflow_modified_at=current.modified_at
    )
    assert response.workflow_id == "wf_1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "running"), [(3, 1), (4, 2)])
async def test_cancel_while_children_run_cancels_them_and_gives_every_item_an_outcome(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch, count: int, running: int
) -> None:
    _set_limits(monkeypatch, 25, running)
    group_id = await _submit(env, _request(count=count, max_concurrency=running))
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    assert await _in_flight(env.database, group_id) == running
    for run_id in run_ids[:running]:
        await _set_child_status(env, run_id, WorkflowRunStatus.running)

    await group_service.cancel_workflow_run_group(group_id, ORG)
    await group_service.recover_workflow_run_groups()

    assert env.executor.executed == run_ids[:running]
    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert group.status == WorkflowRunGroupStatus.finished
    assert [item.run_status for item in group.items] == [WorkflowRunStatus.canceled] * running + [None] * (
        count - running
    )
    assert [item.outcome for item in group.items] == [WorkflowRunGroupItemOutcome.unknown] * running + [
        WorkflowRunGroupItemOutcome.canceled
    ] * (count - running)


@pytest.mark.asyncio
async def test_cancel_cascades_to_a_running_childs_nested_runs_and_keeps_final_statuses(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    finished_nested = await _start_nested_run(env, run_ids[0])
    await _set_child_status(env, finished_nested, WorkflowRunStatus.completed)
    await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)
    await _set_child_status(env, run_ids[1], WorkflowRunStatus.running)
    running_nested = await _start_nested_run(env, run_ids[1])
    completed_nested = await _start_nested_run(env, run_ids[1])
    await _set_child_status(env, completed_nested, WorkflowRunStatus.completed)

    await group_service.cancel_workflow_run_group(group_id, ORG)

    assert await _status(env, run_ids[0]) == WorkflowRunStatus.completed
    assert await _status(env, finished_nested) == WorkflowRunStatus.completed
    assert await _status(env, run_ids[1]) == WorkflowRunStatus.canceled
    assert await _status(env, running_nested) == WorkflowRunStatus.canceled
    assert await _status(env, completed_nested) == WorkflowRunStatus.completed


@pytest.mark.asyncio
async def test_cancel_runs_terminal_side_effects_for_non_final_children_only(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    webhooks: list[str] = []

    async def record_webhook(workflow_run: WorkflowRun, **_: object) -> None:
        webhooks.append(workflow_run.workflow_run_id)

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "execute_workflow_webhook", record_webhook)
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)
    await _set_child_status(env, run_ids[1], WorkflowRunStatus.running)

    await group_service.cancel_workflow_run_group(group_id, ORG)
    await group_service.recover_workflow_run_groups()
    await group_service._cancel_child(run_ids[0], ORG)

    assert webhooks == [run_ids[1]]
    assert await _status(env, run_ids[0]) == WorkflowRunStatus.completed
    assert await _status(env, run_ids[1]) == WorkflowRunStatus.canceled


@pytest.mark.asyncio
async def test_failed_child_keeps_earlier_results_and_later_items_run(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    for run_id, status in zip(
        run_ids, (WorkflowRunStatus.completed, WorkflowRunStatus.failed, WorkflowRunStatus.completed), strict=True
    ):
        await group_service.advance_workflow_run_group(group_id)
        await _set_child_status(env, run_id, status)
    await group_service.advance_workflow_run_group(group_id)

    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert env.executor.executed == run_ids
    assert group.status == WorkflowRunGroupStatus.finished
    assert [item.outcome for item in group.items] == [
        WorkflowRunGroupItemOutcome.completed,
        WorkflowRunGroupItemOutcome.failed,
        WorkflowRunGroupItemOutcome.completed,
    ]


@pytest.mark.asyncio
async def test_each_failed_child_is_classified_by_its_own_step_count(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    for run_id in run_ids:
        await group_service.advance_workflow_run_group(group_id)
        await _set_child_status(env, run_id, WorkflowRunStatus.failed)
    task = await env.database.tasks.create_task(
        url="https://example.com",
        title="login",
        navigation_goal=None,
        data_extraction_goal=None,
        navigation_payload=None,
        organization_id=ORG,
        workflow_run_id=run_ids[1],
    )
    await env.database.tasks.create_step(task.task_id, order=0, retry_index=0, organization_id=ORG)

    group = await group_service.get_workflow_run_group(group_id, ORG)

    assert [item.outcome for item in group.items] == [
        WorkflowRunGroupItemOutcome.failed,
        WorkflowRunGroupItemOutcome.unknown,
        WorkflowRunGroupItemOutcome.failed,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["http_request_block", "recorded_step", "script_run"])
async def test_failure_after_possible_side_effects_is_unknown_and_not_replayed(env: GroupEnv, evidence: str) -> None:
    if evidence == "http_request_block":
        async with env.database.Session() as session:
            await session.execute(
                update(WorkflowModel).values(
                    workflow_definition=run_group_definition(run_group_task_block(), _http_block())
                )
            )
            await session.commit()
    group_id = await _submit(env, _request(count=1))
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    if evidence == "recorded_step":
        task = await env.database.tasks.create_task(
            url="https://example.com",
            title="login",
            navigation_goal=None,
            data_extraction_goal=None,
            navigation_payload=None,
            organization_id=ORG,
            workflow_run_id=run_ids[0],
        )
        await env.database.tasks.create_step(task.task_id, order=0, retry_index=0, organization_id=ORG)
    if evidence == "script_run":
        await env.database.workflow_runs.update_workflow_run(run_ids[0], script_id="s_1")
    await _set_child_status(env, run_ids[0], WorkflowRunStatus.failed)

    await group_service.advance_workflow_run_group(group_id)
    await group_service.recover_workflow_run_groups()

    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert group.items[0].outcome == WorkflowRunGroupItemOutcome.unknown
    assert env.executor.executed == run_ids
    assert await count_rows(env, WorkflowRunModel) == 1


@pytest.mark.asyncio
async def test_terminal_child_advances_the_group_through_the_run_terminal_hook(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = WorkflowService()
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", service)
    monkeypatch.setattr(
        app.AGENT_FUNCTION, "schedule_workflow_run_group_advance", AgentFunction().schedule_workflow_run_group_advance
    )
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    while env.spawned:
        env.spawned.pop().close()

    await service.mark_workflow_run_as_failed_if_not_final(workflow_run_id=run_ids[0], failure_reason="boom")
    while env.spawned:
        await env.spawned.pop()

    assert env.executor.executed == run_ids[:2]


def test_browser_session_inputs_are_rejected() -> None:
    base = {"workflow_id": WPID, "submission_key": "k", "items": [{"key": "a", "parameters": {}}]}
    for field_name in ("browser_session_id", "browser_address", "browser_profile_id"):
        with pytest.raises(ValidationError):
            WorkflowRunGroupCreateRequest.model_validate({**base, field_name: "x"})
        with pytest.raises(ValidationError):
            WorkflowRunGroupCreateRequest.model_validate({**base, "items": [{"key": "a", field_name: "x"}]})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow_values",
    [
        {
            "workflow_definition": {
                **run_group_definition(run_group_task_block()),
                "retry_policy": {"retry_on": [{"status": "failed"}]},
            }
        },
        {"persist_browser_session": True},
        {"browser_profile_id": "bp_1"},
        {"sequential_key": "{{ login }}"},
        {"workflow_definition": run_group_definition()},
        {"browser_profile_key": "profile-{{ login }}"},
        {
            "workflow_definition": run_group_definition(
                run_group_task_block(), _looped_trigger(browser_session_id="{{ session_id }}")
            )
        },
        {
            "workflow_definition": run_group_definition(
                run_group_task_block(), _looped_trigger(wait_for_completion=False)
            )
        },
        {"workflow_definition": {**run_group_definition(run_group_task_block()), "finally_block_label": "login"}},
    ],
)
async def test_versions_a_group_cannot_run_are_rejected(env: GroupEnv, workflow_values: dict[str, object]) -> None:
    async with env.database.Session() as session:
        await session.execute(update(WorkflowModel).values(**workflow_values))
        await session.commit()

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _submit(env)

    assert exc_info.value.status_code == 400
    assert await count_rows(env, WorkflowRunGroupModel) == 0
    assert await count_rows(env, WorkflowRunGroupItemModel) == 0


@pytest.mark.asyncio
async def test_sweep_with_a_stale_read_cannot_reclaim_an_item_another_sweep_just_reclaimed(env: GroupEnv) -> None:
    group_id = await _submit(env)
    assert await env.database.workflow_run_groups.claim_next_item(group_id, "dead-owner") is not None
    await _age_claims(env)
    group = await env.database.workflow_run_groups.get_group(group_id)
    stale_snapshot = await env.database.workflow_run_groups.get_items(group_id)
    assert group is not None
    assert await env.database.workflow_run_groups.reclaim_stale_item(
        group_id, 0, dispatch_token="sweep-a", stale_before=naive_utc_now() - group_service.DISPATCH_GRACE
    )

    await group_service._reconcile_in_flight(group, stale_snapshot)

    assert env.executor.executed == []
    assert (await env.database.workflow_run_groups.get_items(group_id))[0].dispatch_token == "sweep-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("executor_took_the_child", [False, True])
async def test_sweep_fails_a_dispatched_child_no_executor_took_and_leaves_a_queued_one(
    env: GroupEnv, executor_took_the_child: bool
) -> None:
    async def executor_crashes(_: str) -> None:
        raise RuntimeError("executor unavailable")

    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    env.executor.before_queue = None if executor_took_the_child else executor_crashes
    await group_service.advance_workflow_run_group(group_id)
    env.executor.before_queue = None
    await _age_claims(env)

    await group_service.recover_workflow_run_groups()

    if executor_took_the_child:
        assert await _status(env, run_ids[0]) == WorkflowRunStatus.queued
        assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.dispatched
        assert env.executor.executed == run_ids[:1]
    else:
        assert await _status(env, run_ids[0]) == WorkflowRunStatus.failed
        assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.failed_to_start
        assert env.executor.executed == run_ids[:2]


async def _leave_item_zero_unstarted(env: GroupEnv, group_id: str, run_id: str, item_state: str) -> None:
    if item_state == "dispatched":

        async def executor_crashes(_: str) -> None:
            raise RuntimeError("executor unavailable")

        env.executor.before_queue = executor_crashes
        await group_service.advance_workflow_run_group(group_id)
        env.executor.before_queue = None
    else:
        assert await env.database.workflow_run_groups.claim_next_item(group_id, "crashed-owner") is not None
        async with env.database.Session() as session:
            session.add(
                WorkflowRunModel(
                    workflow_run_id=run_id,
                    workflow_id="wf_1",
                    workflow_permanent_id=WPID,
                    organization_id=ORG,
                    status=WorkflowRunStatus.created.value,
                    start_fresh_browser=True,
                )
            )
            await session.commit()
    await _age_claims(env)


@pytest.mark.asyncio
@pytest.mark.parametrize("item_state", ["dispatching", "dispatched"])
async def test_an_item_that_never_started_ends_failed_to_start_when_failing_its_child_advances_the_group(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch, item_state: str
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await _leave_item_zero_unstarted(env, group_id, run_ids[0], item_state)
    fail_run = app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final

    async def fail_then_run_terminal_hook(**kwargs: Any) -> WorkflowRun | None:
        failed = await fail_run(**kwargs)
        await group_service.advance_workflow_run_group(group_id)
        return failed

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "mark_workflow_run_as_failed_if_not_final", fail_then_run_terminal_hook)

    await group_service.recover_workflow_run_groups()

    assert await _status(env, run_ids[0]) == WorkflowRunStatus.failed
    assert (await _states(env, group_id))[:2] == [
        WorkflowRunGroupItemState.failed_to_start,
        WorkflowRunGroupItemState.dispatched,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("executor_status", "outcome"),
    [
        (WorkflowRunStatus.queued, WorkflowRunGroupItemOutcome.canceled),
        (WorkflowRunStatus.running, WorkflowRunGroupItemOutcome.unknown),
    ],
)
async def test_a_child_an_executor_took_while_the_sweep_failed_it_holds_the_next_item_until_it_stops(
    env: GroupEnv,
    monkeypatch: pytest.MonkeyPatch,
    executor_status: WorkflowRunStatus,
    outcome: WorkflowRunGroupItemOutcome,
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await _leave_item_zero_unstarted(env, group_id, run_ids[0], "dispatched")
    finish_item = env.database.workflow_run_groups.finish_item

    async def executor_takes_the_child_once_the_sweep_holds_it(*args: Any, **kwargs: Any) -> bool:
        finished = await finish_item(*args, **kwargs)
        if finished and kwargs["state"] == WorkflowRunGroupItemState.dispatched:
            await _set_child_status(env, run_ids[0], executor_status)
        return finished

    monkeypatch.setattr(
        env.database.workflow_run_groups, "finish_item", executor_takes_the_child_once_the_sweep_holds_it
    )

    await group_service.recover_workflow_run_groups()

    assert await _status(env, run_ids[0]) == WorkflowRunStatus.canceled
    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.dispatched
    assert env.executor.executed == run_ids[:1]

    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.workflow_run_id == run_ids[0])
            .values(finished_at=naive_utc_now() - group_service.CHILD_STOP_SETTLE - timedelta(seconds=1))
        )
        await session.commit()
    await group_service.recover_workflow_run_groups()

    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.done
    assert env.executor.executed == run_ids[:2]
    assert (await group_service.get_workflow_run_group(group_id, ORG)).items[0].outcome == outcome


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_attempts", [group_service.MAX_DISPATCH_ATTEMPTS - 1, group_service.MAX_DISPATCH_ATTEMPTS]
)
async def test_a_dispatch_that_keeps_dying_fails_its_item_at_the_attempt_cap(
    env: GroupEnv, prior_attempts: int
) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    assert await env.database.workflow_run_groups.claim_next_item(group_id, "dead-owner") is not None
    async with env.database.Session() as session:
        await session.execute(update(WorkflowRunGroupItemModel).values(dispatch_attempts=prior_attempts))
        await session.commit()
    await _age_claims(env)

    await group_service.recover_workflow_run_groups()

    if prior_attempts < group_service.MAX_DISPATCH_ATTEMPTS:
        assert env.executor.executed == run_ids[:1]
    else:
        assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.failed_to_start
        assert env.executor.executed == run_ids[1:2]


@pytest.mark.asyncio
async def test_the_child_after_a_failed_preparation_prepares_in_its_own_context(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.INTEGER, key="count", default_value="2"
    )
    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunGroupItemModel)
            .where(WorkflowRunGroupItemModel.position == 0)
            .values(parameters={"login": "cred_1", "count": "abc"})
        )
        await session.commit()
    contexts: dict[str, tuple[str | None, str | None]] = {}

    async def record_context(workflow_run_id: str) -> None:
        context = skyvern_context.current()
        contexts[workflow_run_id] = (context.run_id, context.root_workflow_run_id) if context else (None, None)

    env.executor.before_queue = record_context

    await group_service.advance_workflow_run_group(group_id)

    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.failed_to_start
    assert env.executor.executed == [run_ids[1]]
    assert contexts[run_ids[1]] == (run_ids[1], run_ids[1])


@pytest.mark.asyncio
async def test_scrubbed_group_keeps_no_caller_keys_and_a_replay_of_its_key_conflicts(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)

    assert await env.database.workflow_run_groups.scrub_keys(ORG, [group_id]) == 1

    async with env.database.Session() as session:
        stored = [
            *(await session.scalars(select(WorkflowRunGroupModel.submission_key))).all(),
            *(await session.scalars(select(WorkflowRunGroupItemModel.item_key))).all(),
        ]
    assert not any(raw in value for value in stored for raw in ("sub-1", "acct-"))
    # A group still running when it passes the cap must keep running its pending items with their own inputs.
    await group_service.advance_workflow_run_group(group_id)
    child_parameters = await env.database.workflow_runs.get_workflow_run_parameters(run_ids[0])
    assert [parameter.value for _, parameter in child_parameters] == ["cred_2"]
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _submit(env)
    assert exc_info.value.status_code == 409
    assert await count_rows(env, WorkflowRunGroupModel) == 1
    with pytest.raises(ValidationError):
        _request(key=stored[0])
    with pytest.raises(ValidationError):
        _request(items=[{"key": stored[1], "parameters": {"login": "cred_1"}}])


@pytest.mark.asyncio
async def test_an_edit_landing_between_validation_and_insert_refuses_the_submit(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    validate = app.WORKFLOW_SERVICE.validate_schedule_parameters

    async def edit_after_validation(
        workflow: Workflow,
        organization: Organization,
        request_data: dict[str, Any] | None,
        *,
        workflow_parameters: list[WorkflowParameter] | None = None,
    ) -> None:
        await validate(workflow, organization, request_data, workflow_parameters=workflow_parameters)
        async with env.database.Session() as session:
            await session.execute(update(WorkflowModel).values(modified_at=naive_utc_now() + timedelta(seconds=1)))
            await session.commit()

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "validate_schedule_parameters", edit_after_validation)

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _submit(env)

    assert exc_info.value.status_code == 409
    assert await count_rows(env, WorkflowRunGroupModel) == 0


@pytest.mark.asyncio
async def test_another_organization_cannot_read_or_cancel_a_group(env: GroupEnv) -> None:
    group_id = await _submit(env)

    for call in (
        group_service.get_workflow_run_group,
        group_service.cancel_workflow_run_group,
        group_service.hold_workflow_run_group,
    ):
        with pytest.raises(SkyvernHTTPException) as exc_info:
            await call(group_id, OTHER_ORG)
        assert exc_info.value.status_code == 404

    group = await env.database.workflow_run_groups.get_group(group_id)
    assert group is not None and group.status == WorkflowRunGroupStatus.active


@pytest.mark.asyncio
async def test_item_parameters_are_cleared_once_the_item_leaves_dispatch(env: GroupEnv) -> None:
    group_id = await _submit(env)
    assert await env.database.workflow_run_groups.claim_next_item(group_id, "owner") is not None
    assert await env.database.workflow_run_groups.finish_item(
        group_id,
        0,
        state=WorkflowRunGroupItemState.failed_to_start,
        from_states=(WorkflowRunGroupItemState.dispatching,),
        dispatch_token="owner",
    )
    await group_service.advance_workflow_run_group(group_id)
    items = await env.database.workflow_run_groups.get_items(group_id)
    assert [item.state for item in items[:2]] == [
        WorkflowRunGroupItemState.failed_to_start,
        WorkflowRunGroupItemState.dispatched,
    ]
    assert [item.parameters for item in items] == [{}, {}, {"login": "cred_2"}]

    await group_service.hold_workflow_run_group(group_id, ORG)
    await group_service.cancel_workflow_run_group(group_id, ORG)

    items = await env.database.workflow_run_groups.get_items(group_id)
    assert [item.parameters for item in items] == [{}, {}, {}]
    assert items[2].state == WorkflowRunGroupItemState.canceled
    with pytest.raises(SkyvernHTTPException) as exc_info:
        await group_service.hold_workflow_run_group(group_id, ORG)
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_prepare_error_text_never_reaches_the_item_or_the_group_read(env: GroupEnv) -> None:
    sentinel = "SENTINEL-acct-7731"
    group_id = await _submit(env)
    await env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.INTEGER, key="count", default_value=None
    )
    async with env.database.Session() as session:
        await session.execute(
            update(WorkflowRunGroupItemModel).values(parameters={"login": "cred_1", "count": sentinel})
        )
        await session.commit()

    await group_service.advance_workflow_run_group(group_id)

    item = (await env.database.workflow_run_groups.get_items(group_id))[0]
    assert item.state == WorkflowRunGroupItemState.failed_to_start
    assert item.failure_reason == "Workflow run could not be prepared (InvalidWorkflowParameter)"
    group = await group_service.get_workflow_run_group(group_id, ORG)
    assert sentinel not in group.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("nesting", [0, 1, 2])
@pytest.mark.parametrize(
    ("wait_for_completion", "supplies_session"),
    [(False, False), (True, True)],
    ids=["detached", "sync_into_supplied_session"],
)
async def test_unfresh_trigger_under_a_group_child_fails_before_creating_a_run(
    env: GroupEnv,
    monkeypatch: pytest.MonkeyPatch,
    nesting: int,
    wait_for_completion: bool,
    supplies_session: bool,
) -> None:
    group_id = await _submit(env)
    await group_service.advance_workflow_run_group(group_id)
    trigger_run_id = (await _run_ids(env, group_id))[0]
    for _ in range(nesting):
        trigger_run_id = await _start_nested_run(env, trigger_run_id)
    browser_session_id = (
        (
            await env.database.browser_sessions.create_persistent_browser_session(organization_id=ORG)
        ).persistent_browser_session_id
        if supplies_session
        else None
    )
    runs_before = await count_rows(env, WorkflowRunModel)
    block = WorkflowTriggerBlock(
        label="detached",
        workflow_permanent_id=WPID,
        payload={"login": "cred_1"},
        wait_for_completion=wait_for_completion,
        browser_session_id=browser_session_id,
        output_parameter=make_block_output_parameter("detached"),
    )
    result = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(WorkflowTriggerBlock, "get_workflow_run_context", lambda self, workflow_run_id: MagicMock())
    monkeypatch.setattr(WorkflowTriggerBlock, "record_output_parameter_value", AsyncMock())
    monkeypatch.setattr(WorkflowTriggerBlock, "build_block_result", result)

    await block.execute(workflow_run_id=trigger_run_id, workflow_run_block_id="wrb_detached", organization_id=ORG)

    assert result.await_args is not None and result.await_args.kwargs["success"] is False
    assert await count_rows(env, WorkflowRunModel) == runs_before


@pytest.mark.asyncio
async def test_two_concurrent_repeat_checked_creations_on_postgres_admit_one_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if make_url(str(settings.DATABASE_STRING)).get_backend_name() != "postgresql":
        pytest.skip("requires PostgreSQL row and advisory locks")
    read_latest = workflow_run_groups_repository._latest_group_ids_by_item_key
    reads: list[None] = []
    both_read = asyncio.Event()

    # Holds each creation after its history read, so without the locks both read before either inserts.
    async def read_then_wait_for_the_other(*args: Any) -> dict[str, str]:
        latest = await read_latest(*args)
        reads.append(None)
        if len(reads) >= 2:
            both_read.set()
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(both_read.wait(), 0.5)
        return latest

    monkeypatch.setattr(workflow_run_groups_repository, "_latest_group_ids_by_item_key", read_then_wait_for_the_other)
    database = AgentDB(str(settings.DATABASE_STRING))
    organization = await database.organizations.create_organization(organization_name=f"race-{uuid4().hex}")
    workflow_id, wpid = f"wf_{uuid4().hex}", f"wpid_{uuid4().hex}"
    async with database.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id=workflow_id,
                workflow_permanent_id=wpid,
                organization_id=organization.organization_id,
                title="Workflow",
                version=1,
                workflow_definition=run_group_definition(run_group_task_block()),
            )
        )
        await session.commit()

    async def create(label: str) -> object:
        try:
            return await database.workflow_run_groups.create_group(
                organization_id=organization.organization_id,
                workflow_permanent_id=wpid,
                requested_version=1,
                workflow_id=workflow_id,
                submission_key=f"copilot:{label}:key",
                input_fingerprint=label,
                items=[("cred_race", {})],
                expected_latest_groups=("copilot:", {}),
            )
        except GroupAccountsRanSinceReview as e:
            return e

    try:
        results = await asyncio.gather(create("a"), create("b"))
    finally:
        await database.engine.dispose()

    assert sum(isinstance(result, GroupAccountsRanSinceReview) for result in results) == 1


@pytest.mark.asyncio
async def test_advances_fill_the_slots_the_group_stored_and_no_more_after_the_limit_rises(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = _set_limits(monkeypatch, 500, 4)
    read_parameters = AsyncMock(wraps=app.WORKFLOW_SERVICE.get_workflow_parameters)
    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_parameters", read_parameters)
    response = await group_service.submit_workflow_run_group(env.organization, _request(count=30, max_concurrency=4))
    assert len(response.items) == 30
    assert read_parameters.await_count == 1
    limits.return_value = RunGroupLimits(500, 8)

    await group_service.advance_workflow_run_group(response.workflow_run_group_id)
    await group_service.advance_workflow_run_group(response.workflow_run_group_id)

    assert await _in_flight(env.database, response.workflow_run_group_id) == 4
    assert len(env.executor.submitted) == 4


@pytest.mark.asyncio
async def test_each_finished_child_frees_exactly_one_slot_for_the_next_item(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_limits(monkeypatch, 25, 3)
    group_id = await _submit(env, _request(count=6, max_concurrency=3))
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    assert env.executor.submitted == run_ids[:3]

    await _set_child_status(env, run_ids[1], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)

    assert env.executor.submitted == run_ids[:4]
    assert await _in_flight(env.database, group_id) == 3

    await _set_child_status(env, run_ids[0], WorkflowRunStatus.failed)
    await _set_child_status(env, run_ids[2], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)

    assert env.executor.submitted == run_ids[:6]
    assert await _in_flight(env.database, group_id) == 3


@pytest.mark.asyncio
async def test_an_item_failed_after_the_unlocked_read_is_not_overwritten_to_done(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_id = await _submit(env)
    await group_service.advance_workflow_run_group(group_id)
    repository = env.database.workflow_run_groups
    lock_group = repository._lock_group

    async def fail_the_item_just_before_the_lock(
        session: AsyncSession, workflow_run_group_id: str
    ) -> WorkflowRunGroupStatus | None:
        await session.execute(
            update(WorkflowRunGroupItemModel)
            .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
            .where(WorkflowRunGroupItemModel.position == 0)
            .values(state=WorkflowRunGroupItemState.failed_to_start.value)
        )
        return await lock_group(session, workflow_run_group_id)

    monkeypatch.setattr(repository, "_lock_group", fail_the_item_just_before_the_lock)

    await repository.finish_in_flight_items_done(group_id, [0])

    assert (await _states(env, group_id))[0] == WorkflowRunGroupItemState.failed_to_start


@pytest.mark.asyncio
async def test_finishing_an_already_finished_item_leaves_the_group_row_untouched(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_limits(monkeypatch, 25, 2)
    group_id = await _submit(env, _request(count=2, max_concurrency=2))
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)
    item = await env.database.workflow_run_groups.get_item_by_workflow_run_id(run_ids[0])
    assert item is not None and item.state == WorkflowRunGroupItemState.done
    before = await env.database.workflow_run_groups.get_group(group_id)

    await env.database.workflow_run_groups.finish_in_flight_items_done(group_id, [item.position])

    after = await env.database.workflow_run_groups.get_group(group_id)
    assert before is not None and after is not None and after.modified_at == before.modified_at


def test_fingerprint_at_the_default_concurrency_matches_the_payload_without_the_field() -> None:
    request = _request()
    payload = {
        "workflow_id": request.workflow_id,
        "version": request.version,
        "items": [{"key": item.key, "parameters": item.parameters} for item in request.items],
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = hmac.new(
        settings.SECRET_KEY.encode(),
        b"skyvern.workflow_run_group_submission.v1\0" + serialized.encode(),
        sha256,
    ).hexdigest()

    assert request.max_concurrency == DEFAULT_MAX_CONCURRENCY
    assert group_service.submission_fingerprint(request) == expected


@pytest.mark.asyncio
async def test_concurrent_advances_on_postgres_never_exceed_the_groups_max_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if make_url(str(settings.DATABASE_STRING)).get_backend_name() != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    database = AgentDB(str(settings.DATABASE_STRING))
    dispatched: list[int] = []

    async def hold_in_flight(group: WorkflowRunGroup, item: WorkflowRunGroupItem, dispatch_token: str) -> bool:
        dispatched.append(item.position)
        return True

    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(group_service, "_dispatch_item", hold_in_flight)
    try:
        organization = await database.organizations.create_organization(organization_name=f"race-{uuid4().hex}")
        group = await database.workflow_run_groups.create_group(
            organization_id=organization.organization_id,
            workflow_permanent_id=f"wpid_{uuid4().hex}",
            requested_version=None,
            workflow_id=f"wf_{uuid4().hex}",
            submission_key=f"race-{uuid4().hex}",
            input_fingerprint="race",
            items=[(f"acct-{i}", {}) for i in range(10)],
            max_concurrency=4,
        )
        await asyncio.gather(*(group_service.advance_workflow_run_group(group.workflow_run_group_id) for _ in range(6)))
        in_flight = await _in_flight(database, group.workflow_run_group_id)
    finally:
        await database.engine.dispose()

    # No item leaves flight here, so the final count bounds every moment of the race.
    assert in_flight == 4
    assert len(dispatched) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org_limits", "count", "max_concurrency", "limit"),
    [
        (None, 26, 1, 25),
        (RunGroupLimits(500, 4), 3, 8, 4),
    ],
    ids=["no_flag_26_items", "concurrency_above_org_limit"],
)
async def test_submit_over_the_organizations_limits_is_a_400_naming_the_limit_and_writes_nothing(
    env: GroupEnv,
    monkeypatch: pytest.MonkeyPatch,
    org_limits: RunGroupLimits | None,
    count: int,
    max_concurrency: int,
    limit: int,
) -> None:
    if org_limits is not None:
        _set_limits(monkeypatch, *org_limits)

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _submit(env, _request(count=count, max_concurrency=max_concurrency))

    assert exc_info.value.status_code == 400
    assert f"at most {limit} " in str(exc_info.value)
    assert await count_rows(env, WorkflowRunGroupModel) == 0


@pytest.mark.asyncio
async def test_resubmitting_a_key_with_a_different_max_concurrency_conflicts(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_limits(monkeypatch, 500, 4)
    await _submit(env, _request())

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _submit(env, _request(max_concurrency=2))

    assert exc_info.value.status_code == 409


async def _subscriptions(env: GroupEnv) -> dict[str, WorkflowRunGroupProgressSubscriptionModel]:
    async with env.database.Session() as session:
        rows = await session.scalars(select(WorkflowRunGroupProgressSubscriptionModel))
        return {row.consumer_key: row for row in rows}


async def _hold(group_id: str) -> None:
    await group_service.hold_workflow_run_group(group_id, ORG)


async def _save_version(
    env: GroupEnv,
    version: int,
    definition: dict[str, Any] | None = None,
    login_type: WorkflowParameterType = WorkflowParameterType.CREDENTIAL_ID,
) -> Workflow:
    async with env.database.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id=f"wf_{version}",
                workflow_permanent_id=WPID,
                organization_id=ORG,
                title="Workflow",
                version=version,
                workflow_definition=definition or run_group_definition(run_group_task_block()),
            )
        )
        await session.commit()
    await env.database.workflow_params.create_workflow_parameter(
        workflow_id=f"wf_{version}", workflow_parameter_type=login_type, key="login", default_value=None
    )
    saved = await env.database.workflows.get_workflow(workflow_id=f"wf_{version}", organization_id=ORG)
    assert saved is not None
    return saved


async def _child_versions(env: GroupEnv, run_ids: Sequence[str]) -> list[str | None]:
    runs = [await env.database.workflow_runs.get_workflow_run(run_id) for run_id in run_ids]
    return [run.workflow_id if run else None for run in runs]


@pytest.mark.asyncio
@pytest.mark.parametrize("hold_at", ["before_claim", "between_claim_and_flip", "before_the_last_row_settles"])
async def test_a_held_group_starts_no_new_row_and_its_pending_inputs_survive_recovery(
    env: GroupEnv, hold_at: str
) -> None:
    group_id = await _submit(env, _request(count=1 if hold_at == "before_the_last_row_settles" else 3))
    run_ids = await _run_ids(env, group_id)
    inputs = [item.parameters for item in await env.database.workflow_run_groups.get_items(group_id)]

    if hold_at == "before_claim":
        await _hold(group_id)
        await _hold(group_id)
        await group_service.advance_workflow_run_group(group_id)
    elif hold_at == "between_claim_and_flip":
        group = await env.database.workflow_run_groups.get_group(group_id)
        claimed = await env.database.workflow_run_groups.claim_next_item(group_id, "owner")
        assert group is not None and claimed is not None
        await _hold(group_id)
        assert await group_service._dispatch_item(group, claimed.item, "owner") is True
        await _set_child_status(env, run_ids[0], WorkflowRunStatus.running)
        await group_service.recover_workflow_run_groups()
        assert await _status(env, run_ids[0]) == WorkflowRunStatus.running
        await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    else:
        await group_service.advance_workflow_run_group(group_id)
        await _hold(group_id)
        await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
        # The process died after marking the last row done and before finishing the group.
        await env.database.workflow_run_groups.finish_in_flight_items_done(group_id, [0])
    await group_service.recover_workflow_run_groups()

    group_after = await env.database.workflow_run_groups.get_group(group_id)
    items = await env.database.workflow_run_groups.get_items(group_id)
    started = 0 if hold_at == "before_claim" else 1
    assert env.executor.executed == run_ids[:started]
    assert [item.state for item in items[:started]] == [WorkflowRunGroupItemState.done] * started
    assert [item.state for item in items[started:]] == [WorkflowRunGroupItemState.pending] * (len(items) - started)
    assert [item.parameters for item in items[started:]] == inputs[started:]
    assert group_after is not None
    expected_status = WorkflowRunGroupStatus.finished if not items[started:] else WorkflowRunGroupStatus.paused
    assert group_after.status == expected_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status_code"),
    [
        ("edited_after_review", 409),
        ("newer_version_saved", 409),
        ("save_in_progress", 409),
        ("no_blocks", 400),
        ("invalid_row_input", 400),
        ("not_held", 409),
        ("not_held_and_invalid_row_input", 409),
        ("rows_in_flight_on_a_version_change", 409),
    ],
)
async def test_an_invalid_resume_writes_nothing_and_leaves_the_group_as_it_was(
    env: GroupEnv, monkeypatch: pytest.MonkeyPatch, refusal: str, status_code: int
) -> None:
    group_id = await _submit(env)
    if refusal == "rows_in_flight_on_a_version_change":
        await group_service.advance_workflow_run_group(group_id)
    if not refusal.startswith("not_held"):
        await _hold(group_id)
    reviewed = await _save_version(
        env,
        2,
        definition=run_group_definition() if refusal == "no_blocks" else None,
        login_type=WorkflowParameterType.INTEGER
        if refusal.endswith("invalid_row_input")
        else WorkflowParameterType.CREDENTIAL_ID,
    )
    if refusal == "edited_after_review":
        await app.WORKFLOW_SERVICE.update_workflow_definition(workflow_id="wf_2", organization_id=ORG, title="Edited")
    if refusal == "newer_version_saved":
        await _save_version(env, 3)
    group_before = await env.database.workflow_run_groups.get_group(group_id)
    items_before = await env.database.workflow_run_groups.get_items(group_id)
    spawned_before = len(env.spawned)

    with pytest.raises(SkyvernHTTPException) as exc_info:
        async with contextlib.AsyncExitStack() as save:
            if refusal == "save_in_progress":
                monkeypatch.setattr(workflows_repository, "WORKFLOW_CREATION_LOCK_TIMEOUT_SECONDS", 0.05)
                await save.enter_async_context(env.database._sqlite_workflow_creation_lock)
            await group_service.resume_workflow_run_group(
                env.organization, group_id, version=2, expected_workflow_modified_at=reviewed.modified_at
            )

    assert exc_info.value.status_code == status_code
    assert await env.database.workflow_run_groups.get_group(group_id) == group_before
    assert await env.database.workflow_run_groups.get_items(group_id) == items_before
    assert len(env.spawned) == spawned_before


@pytest.mark.asyncio
async def test_resume_on_a_reviewed_new_version_runs_only_the_remaining_rows_on_it(env: GroupEnv) -> None:
    group_id = await _submit(env)
    run_ids = await _run_ids(env, group_id)
    await group_service.advance_workflow_run_group(group_id)
    await _hold(group_id)
    # Only a version change waits for the running row; resuming on the version it runs on does not.
    running_version = await env.database.workflows.get_workflow(workflow_id="wf_1", organization_id=ORG)
    assert running_version is not None
    same_version = await group_service.resume_workflow_run_group(
        env.organization, group_id, version=1, expected_workflow_modified_at=running_version.modified_at
    )
    assert (same_version.status, same_version.workflow_id) == (WorkflowRunGroupStatus.active, "wf_1")
    await _hold(group_id)
    await _set_child_status(env, run_ids[0], WorkflowRunStatus.completed)
    await group_service.recover_workflow_run_groups()
    snapshot_before_resume = await env.database.workflow_run_groups.get_group(group_id)
    assert snapshot_before_resume is not None
    reviewed = await _save_version(env, 2)

    resumed = await group_service.resume_workflow_run_group(
        env.organization, group_id, version=2, expected_workflow_modified_at=reviewed.modified_at
    )
    assert (resumed.status, resumed.workflow_id, resumed.requested_version) == (
        WorkflowRunGroupStatus.active,
        "wf_2",
        None,
    )
    # A claim made after the resume, then reclaimed by a sweep still holding the pre-resume snapshot.
    assert await env.database.workflow_run_groups.claim_next_item(group_id, "dead-owner") is not None
    await _age_claims(env)
    await group_service._reconcile_in_flight(
        snapshot_before_resume, await env.database.workflow_run_groups.get_items(group_id)
    )
    await _set_child_status(env, run_ids[1], WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)

    assert env.executor.executed == run_ids
    assert await _child_versions(env, run_ids) == ["wf_1", "wf_2", "wf_2"]
    retry = await group_service.submit_workflow_run_group(env.organization, _request())
    assert (retry.workflow_run_group_id, retry.workflow_id) == (group_id, "wf_2")
    assert await count_rows(env, WorkflowRunGroupModel) == 1


@pytest.mark.asyncio
async def test_progress_subscriptions_on_six_rows_come_due_at_their_target_or_when_the_group_finishes(
    env: GroupEnv,
) -> None:
    repository = env.database.workflow_run_groups
    group_id = await _submit(env, _request(count=6))

    async def arm(consumer_key: str, after_more_final: int | None, user_id: str | None = USER) -> ProgressArmResult:
        return await group_service.arm_workflow_run_group_progress(
            ORG, consumer_key, group_id, after_more_final, user_id
        )

    async def finish_rows(state: WorkflowRunGroupItemState, *positions: int) -> None:
        for position in positions:
            assert await repository.finish_item(
                group_id, position, state=state, from_states=(WorkflowRunGroupItemState.pending,)
            )
        await repository.finish_group_if_complete(group_id)

    lease = group_service.PROGRESS_CLAIM_LEASE

    async def due() -> dict[str, ProgressDelivery]:
        claimed = await repository.claim_due_progress(10, lease)
        return {delivery.consumer_key: delivery for delivery in claimed}

    for out_of_range in (0, 7):
        with pytest.raises(SkyvernHTTPException) as exc_info:
            await arm("after", out_of_range)
        assert exc_info.value.status_code == 400
        assert "from 1 to 6: 0 of 6 rows" in str(exc_info.value)
    assert await count_rows(env, WorkflowRunGroupProgressSubscriptionModel) == 0
    assert (await arm("after", 2)).outcome == "armed"
    assert (await arm("finish", None)).outcome == "armed"

    await finish_rows(WorkflowRunGroupItemState.failed_to_start, 0)
    assert await due() == {}
    await finish_rows(WorkflowRunGroupItemState.canceled, 1)
    first = (await due())["after"]
    assert (first.target_final_count, first.initiated_by_user_id) == (2, USER)
    assert await repository.renew_progress(first, timedelta(hours=1)) is True
    assert await repository.renew_progress(first.model_copy(update={"claim_token": "stale"}), lease) is False
    assert (await _subscriptions(env))["after"].claim_expires_at > naive_utc_now() + lease

    replaced = await arm("after", 1, None)
    assert replaced.outcome == "replaced" and replaced.arm_id != first.arm_id
    assert await repository.ack_progress(first) is False
    assert await repository.renew_progress(first, lease) is False
    assert await due() == {}
    stored = await _subscriptions(env)
    assert (stored["after"].arm_id, stored["after"].initiated_by_user_id) == (replaced.arm_id, None)
    assert stored["finish"].initiated_by_user_id == USER

    await finish_rows(WorkflowRunGroupItemState.done, 2, 3, 4, 5)
    final = await due()
    assert sorted(final) == ["after", "finish"]
    assert (final["after"].arm_id, final["after"].target_final_count) == (replaced.arm_id, 3)
    assert (final["after"].initiated_by_user_id, final["finish"].initiated_by_user_id) == (None, USER)
    assert (await arm("after", 1)).outcome == "already_finished"
    assert await repository.ack_progress(final["after"]) is True
    assert await count_rows(env, WorkflowRunGroupProgressSubscriptionModel) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hook_result", "deliveries_per_sweep"),
    [
        ("returns", [1, 0]),
        ("another_worker_claimed_after_this_sweep_read", [0]),
        ("crashed_before_ack", [0, 1, 0]),
        ("busy", [1] * 6),
        ("canceled", [1] * 6),
        ("raises", [1] * 5 + [0]),
        ("hangs", [1] * 5 + [0]),
        ("more_due_than_slots", [group_service.MAX_PROGRESS_CONSUMERS]),
    ],
)
async def test_recovery_gives_a_due_delivery_one_owner_and_settles_it_by_what_the_hook_did(
    env: GroupEnv,
    monkeypatch: pytest.MonkeyPatch,
    progress_consumers: set[asyncio.Task[None]],
    hook_result: str,
    deliveries_per_sweep: list[int],
) -> None:
    repository = env.database.workflow_run_groups
    group_id = await _submit(env, _request(key="watched", count=1))
    other_group_id = await _submit(env, _request(key="other"))
    consumer_count = group_service.MAX_PROGRESS_CONSUMERS + 1 if hook_result == "more_due_than_slots" else 1
    for n in range(consumer_count):
        await group_service.arm_workflow_run_group_progress(ORG, f"consumer-{n}", group_id, None, USER)
    await repository.finish_item(
        group_id, 0, state=WorkflowRunGroupItemState.canceled, from_states=(WorkflowRunGroupItemState.pending,)
    )
    await repository.finish_group_if_complete(group_id)
    if hook_result == "crashed_before_ack":
        assert len(await repository.claim_due_progress(10, group_service.PROGRESS_CLAIM_LEASE)) == 1
    deliveries: list[ProgressDelivery] = []
    hook_started = asyncio.Event()

    async def hook(delivery: ProgressDelivery) -> None:
        deliveries.append(delivery)
        hook_started.set()
        if hook_result == "busy":
            raise group_service.ProgressConsumerBusy
        if hook_result == "raises":
            raise RuntimeError("consumer failed")
        if hook_result in ("hangs", "canceled", "more_due_than_slots"):
            await asyncio.Event().wait()

    consumers = progress_consumers
    monkeypatch.setattr(group_service, "progress_hook", hook)
    if hook_result == "hangs":
        monkeypatch.setattr(group_service, "PROGRESS_HOOK_TIMEOUT", timedelta(milliseconds=50))
    if hook_result == "another_worker_claimed_after_this_sweep_read":
        scalar = AsyncSession.scalar

        async def scalar_after_another_workers_claim(
            session: AsyncSession, statement: Executable, *args: Any, **kwargs: Any
        ) -> Any:
            table = WorkflowRunGroupProgressSubscriptionModel.__tablename__
            if isinstance(statement, Update) and statement.table.name == table:
                await session.execute(
                    update(WorkflowRunGroupProgressSubscriptionModel).values(
                        claim_token="another-worker", claim_expires_at=naive_utc_now() + timedelta(minutes=20)
                    )
                )
            return await scalar(session, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "scalar", scalar_after_another_workers_claim)
    if hook_result == "more_due_than_slots":
        claim_due_progress = repository.claim_due_progress
        both_sweeps_sized_their_claims = asyncio.Event()
        claim_limits: list[int] = []
        one_claim_at_a_time = asyncio.Lock()

        async def claim_once_both_sweeps_overlap(limit: int, lease: timedelta) -> list[ProgressDelivery]:
            claim_limits.append(limit)
            if len(claim_limits) == 2:
                both_sweeps_sized_their_claims.set()
            async with asyncio.timeout(5):
                await both_sweeps_sized_their_claims.wait()
            async with one_claim_at_a_time:
                return await claim_due_progress(limit, lease)

        monkeypatch.setattr(repository, "claim_due_progress", claim_once_both_sweeps_overlap)

    for sweep, expected in enumerate(deliveries_per_sweep):
        delivered_before = len(deliveries)
        hook_started.clear()
        # A release lets a second sweep in the same round redeliver, so only cases that never release race two sweeps.
        recoveries = 2 if hook_result in ("returns", "more_due_than_slots") else 1
        await asyncio.gather(*(group_service.recover_workflow_run_groups() for _ in range(recoveries)))
        if hook_result == "more_due_than_slots":
            break
        if hook_result == "canceled" and consumers:
            await hook_started.wait()
            for consumer in consumers:
                consumer.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        assert len(deliveries) - delivered_before == expected, f"sweep {sweep}"
        if hook_result == "crashed_before_ack" and sweep == 0:
            async with env.database.Session() as session:
                await session.execute(
                    update(WorkflowRunGroupProgressSubscriptionModel).values(
                        claim_expires_at=naive_utc_now() - timedelta(seconds=1)
                    )
                )
                await session.commit()

    subscriptions = list((await _subscriptions(env)).values())
    assert all(delivery.initiated_by_user_id == USER for delivery in deliveries)
    assert env.executor.executed == (await _run_ids(env, other_group_id))[:1]
    if hook_result == "more_due_than_slots":
        assert len(consumers) == group_service.MAX_PROGRESS_CONSUMERS
        assert sum(subscription.claim_token is not None for subscription in subscriptions) == len(consumers)
        async with asyncio.timeout(5):
            while len(deliveries) < len(consumers):
                await asyncio.sleep(0.01)
        for consumer in consumers:
            consumer.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        released = (await _subscriptions(env)).values()
        assert [subscription.claim_token for subscription in released] == [None] * consumer_count
    elif hook_result == "another_worker_claimed_after_this_sweep_read":
        assert [subscription.claim_token for subscription in subscriptions] == ["another-worker"]
    elif deliveries_per_sweep[-1]:
        assert [(s.claim_token, s.failure_count) for s in subscriptions] == [(None, 0)]
    else:
        assert subscriptions == []
