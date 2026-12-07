"""Tests for WorkflowRunsRepository.create_workflow_run_parameters batch method."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.sql.sqltypes import NullType
from structlog.testing import capture_logs
from structlog.types import EventDict

from skyvern.constants import EMBER_RUN_CREATOR
from skyvern.forge import app
from skyvern.forge.agent import _v3_failure_category
from skyvern.forge.failure_classifier import (
    CLASSIFIER_VERSION,
    FailureCategory,
    classify_from_failure_reason,
    derive_failure_attribution,
)
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.db.agent_db import AgentDB, _build_engine
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.enums import BrowserSeedSource
from skyvern.forge.sdk.db.exceptions import RunsListSearchCanceled
from skyvern.forge.sdk.db.id import generate_task_id, generate_workflow_run_id
from skyvern.forge.sdk.db.models import (
    ArtifactModel,
    CredentialModel,
    CredentialParameterModel,
    OrganizationModel,
    PersistentBrowserSessionModel,
    TaskModel,
    TaskRunModel,
    TaskV2Model,
    WorkflowModel,
    WorkflowParameterModel,
    WorkflowRunAttemptModel,
    WorkflowRunBlockModel,
    WorkflowRunCredentialSelectionModel,
    WorkflowRunModel,
    WorkflowRunParameterModel,
)
from skyvern.forge.sdk.db.repositories import workflow_run_attempts as attempts_repository_module
from skyvern.forge.sdk.db.repositories import workflow_runs as workflow_runs_repository
from skyvern.forge.sdk.db.repositories.workflow_run_attempts import TerminalSideEffectCheckpoint
from skyvern.forge.sdk.db.repositories.workflow_runs import (
    RUN_INPUT_SEARCH_ACCESS,
    RunInputSearchAccess,
    WorkflowRunsRepository,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import FORCED_WORKFLOW_SESSION_RUNNABLE_TYPE
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.workflow import service as workflow_service_module
from skyvern.forge.sdk.workflow.models.parameter import CredentialParameter
from skyvern.forge.sdk.workflow.models.workflow import WorkflowDefinition, WorkflowRun, WorkflowRunStatus
from skyvern.forge.sdk.workflow.retry_policy import (
    LEASE_TAKEOVER_SECONDS,
    WEBHOOK_FALLBACK_GRACE_SECONDS,
    is_retry_eligible_run,
)
from skyvern.forge.taskv3.loop import LoopOutcome
from skyvern.schemas.run_enums import RunType
from skyvern.schemas.runs import MAX_SEARCH_FETCH_LIMIT
from skyvern.schemas.workflows import WorkflowRetryPolicy
from tests.unit.conftest import SqliteEngineFactory
from tests.unit.statement_timeout_fakes import FakeQueryCanceled


class _SessionContext:
    def __init__(self, session: MagicMock) -> None:
        self._session = session

    async def __aenter__(self) -> MagicMock:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def first(self) -> Any:
        return self._value


class _EmptyExecuteResult:
    def mappings(self) -> _EmptyExecuteResult:
        return self

    def all(self) -> list[Any]:
        return []


def _where_clause_sql(query: Any) -> str:
    return str(query.whereclause.compile(compile_kwargs={"literal_binds": True}))


def _query_sql(query: Any) -> str:
    return str(query.compile(compile_kwargs={"literal_binds": True}))


def _assert_not_filtering_ember_authored_workflows(where_clause: str) -> None:
    assert "workflows.created_by" not in where_clause
    assert "workflows.edited_by" not in where_clause


@pytest_asyncio.fixture
async def sqlite_engine(sqlite_engine_factory: SqliteEngineFactory) -> AsyncEngine:
    return sqlite_engine_factory(build_engine=_build_engine)


@pytest_asyncio.fixture
async def sqlite_db(sqlite_engine: AsyncEngine) -> AgentDB:
    return AgentDB(str(sqlite_engine.url), db_engine=sqlite_engine)


@pytest.fixture
def run_reader_search() -> Iterator[None]:
    token = RUN_INPUT_SEARCH_ACCESS.set(RunInputSearchAccess(run_inputs=True, agent_definition=True))
    yield
    RUN_INPUT_SEARCH_ACCESS.reset(token)


def _workflow_run_model(
    *,
    workflow_run_id: str,
    queued_at: datetime,
    browser_session_id: str | None = None,
    debug_session_id: str | None = None,
    sequential_key: str | None = None,
    workflow_permanent_id: str = "wpid_test",
    workflow_id: str = "wf_test",
    status: str = WorkflowRunStatus.queued.value,
    organization_id: str = "org_test",
    sequential_credential_id: str | None = None,
    failure_category: list[dict[str, Any]] | None = None,
    browser_profile_id: str | None = None,
    webhook_callback_url: str | None = None,
    otp_request_id: str | None = None,
    started_at: datetime | None = None,
) -> WorkflowRunModel:
    return WorkflowRunModel(
        workflow_run_id=workflow_run_id,
        workflow_id=workflow_id,
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
        browser_session_id=browser_session_id,
        browser_profile_id=browser_profile_id,
        webhook_callback_url=webhook_callback_url,
        debug_session_id=debug_session_id,
        status=status,
        sequential_key=sequential_key,
        sequential_credential_id=sequential_credential_id,
        created_at=queued_at,
        modified_at=queued_at,
        queued_at=queued_at,
        started_at=started_at,
        otp_request_id=otp_request_id,
        failure_category=failure_category,
    )


async def _assert_public_workflow_run_lists_filter_strict_reservations_by_projected_status(
    sqlite_db: AgentDB,
) -> None:
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    organization_id = "org_status_projection"
    async with sqlite_db.Session() as session:
        session.add(
            OrganizationModel(organization_id=organization_id, organization_name="Status Projection Organization")
        )
        session.add(
            WorkflowModel(
                workflow_id="wf_test",
                workflow_permanent_id="wpid_test",
                organization_id=organization_id,
                title="Strict reservation status reads",
                workflow_definition={},
                version=1,
            )
        )
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_reserved",
                    queued_at=now,
                    status=WorkflowRunStatus.running.value,
                    organization_id=organization_id,
                    otp_request_id="otp_reserved",
                ),
                _workflow_run_model(
                    workflow_run_id="wr_started",
                    queued_at=now - timedelta(seconds=1),
                    status=WorkflowRunStatus.running.value,
                    organization_id=organization_id,
                    otp_request_id="otp_started",
                    started_at=now,
                ),
            ]
        )
        await session.commit()

    async def run_ids(method: str, status: WorkflowRunStatus, *, projected: bool) -> list[str]:
        kwargs: dict[str, Any] = {
            "organization_id": organization_id,
            "status": [status],
            "project_status_for_reads": projected,
        }
        if method == "per_workflow":
            kwargs["workflow_permanent_id"] = "wpid_test"
            runs = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(**kwargs)
        elif method == "workflow":
            runs = await sqlite_db.workflow_runs.get_workflow_runs(**kwargs)
        else:
            runs = await sqlite_db.workflow_runs.get_all_runs(**kwargs)
        return [run.workflow_run_id for run in runs if isinstance(run, WorkflowRun)]

    for method in ("all", "workflow", "per_workflow"):
        assert await run_ids(method, WorkflowRunStatus.queued, projected=True) == ["wr_reserved"]
        assert await run_ids(method, WorkflowRunStatus.running, projected=True) == ["wr_started"]
        assert await run_ids(method, WorkflowRunStatus.running, projected=False) == ["wr_reserved", "wr_started"]

    assert (
        await sqlite_db.workflow_runs.get_workflow_runs_count(
            organization_id, [WorkflowRunStatus.queued], project_status_for_reads=True
        )
        == 1
    )
    assert (
        await sqlite_db.workflow_runs.get_workflow_runs_count(
            organization_id, [WorkflowRunStatus.running], project_status_for_reads=True
        )
        == 1
    )
    assert await sqlite_db.workflow_runs.get_workflow_runs_count(organization_id, [WorkflowRunStatus.running]) == 2

    reserved = (
        await sqlite_db.workflow_runs.get_workflow_runs(
            organization_id, status=[WorkflowRunStatus.queued], project_status_for_reads=True
        )
    )[0]
    assert reserved.status == WorkflowRunStatus.running
    assert reserved.model_dump(mode="json")["status"] == WorkflowRunStatus.queued.value


def _credential_run(
    workflow_run_id: str, queued_at: datetime, credential_id: str | None, **kwargs: Any
) -> WorkflowRunModel:
    kwargs.setdefault("browser_session_id", f"pbs_{workflow_run_id}")
    return _workflow_run_model(
        workflow_run_id=workflow_run_id,
        queued_at=queued_at,
        sequential_credential_id=credential_id,
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clear_browser_address, replacement_browser_address, expected_browser_address",
    [
        (False, None, "caller-cdp.example.test"),
        (False, "healthy-cdp.example.test", "healthy-cdp.example.test"),
        (True, None, None),
    ],
)
async def test_prepare_next_attempt_clears_only_server_assigned_browser_address(
    sqlite_db: AgentDB,
    clear_browser_address: bool,
    replacement_browser_address: str | None,
    expected_browser_address: str | None,
) -> None:
    now = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)
    workflow_run_id = "wr_prepare_address"
    workflow_run = _workflow_run_model(
        workflow_run_id=workflow_run_id,
        queued_at=now,
        status=WorkflowRunStatus.failed.value,
    )
    workflow_run.browser_address = "caller-cdp.example.test"
    attempt = WorkflowRunAttemptModel(
        workflow_run_id=workflow_run.workflow_run_id,
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now,
    )
    async with sqlite_db.Session() as session:
        session.add_all([workflow_run, attempt])
        await session.commit()

    preparation = await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=None,
        clear_browser_address=clear_browser_address,
        replacement_browser_address=replacement_browser_address,
    )

    assert preparation.status == "inserted"
    async with sqlite_db.Session() as session:
        reopened = await session.get(WorkflowRunModel, workflow_run_id)
        assert reopened is not None
        assert reopened.browser_address == expected_browser_address
        assert reopened.status == WorkflowRunStatus.queued.value


@pytest.mark.asyncio
async def test_routed_task_queue_reaches_the_run_but_never_its_api_payload(sqlite_db: AgentDB) -> None:
    now = datetime(2026, 9, 25, 12, 0, tzinfo=UTC)
    async with sqlite_db.Session() as session:
        session.add(_workflow_run_model(workflow_run_id="wr_routed", queued_at=now))
        await session.commit()

    await sqlite_db.workflow_runs.update_workflow_run_routing("wr_routed", "fairness-patchright-1vcpu-4gb", "aws")

    run = await sqlite_db.workflow_runs.get_workflow_run("wr_routed", "org_test")
    assert run is not None
    assert run.task_queue == "fairness-patchright-1vcpu-4gb"
    assert "task_queue" not in run.model_dump()
    await _assert_public_workflow_run_lists_filter_strict_reservations_by_projected_status(sqlite_db)
    await _assert_get_all_runs_v2_projects_and_filters_strict_reservation_as_queued(sqlite_db)


@pytest.mark.asyncio
async def test_prepare_next_attempt_reopens_the_task_run_mirror(sqlite_db: AgentDB) -> None:
    now = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)
    workflow_run_id = "wr_prepare_task_run"
    workflow_run = _workflow_run_model(
        workflow_run_id=workflow_run_id,
        queued_at=now,
        status=WorkflowRunStatus.failed.value,
    )
    attempt = WorkflowRunAttemptModel(
        workflow_run_id=workflow_run_id,
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now,
    )
    task_run = _task_run_model(
        run_id=workflow_run_id,
        created_at=now,
        workflow_permanent_id="wpid_test",
        status=WorkflowRunStatus.failed.value,
    )
    task_run.started_at = now.replace(tzinfo=None)
    task_run.finished_at = (now + timedelta(minutes=5)).replace(tzinfo=None)
    async with sqlite_db.Session() as session:
        session.add_all([workflow_run, attempt, task_run])
        await session.commit()

    preparation = await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=None,
    )

    assert preparation.status == "inserted"
    async with sqlite_db.Session() as session:
        mirrored = await session.get(TaskRunModel, f"tr_{workflow_run_id}")
        assert mirrored is not None
        assert (mirrored.status, mirrored.started_at, mirrored.finished_at) == (
            WorkflowRunStatus.queued.value,
            None,
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strategy, seed_source, pool_size, sequential, retained_session, retained_address, replacement_address, resets_seed",
    [
        ("random", BrowserSeedSource.credential, 2, False, None, None, None, True),
        *[
            ("round_robin", *case)
            for case in [
                (BrowserSeedSource.credential, 2, False, None, None, None, True),
                (BrowserSeedSource.own_memory, 2, False, None, None, None, True),
                (BrowserSeedSource.credential, 1, False, None, None, None, False),
                (BrowserSeedSource.credential, 2, True, None, None, None, False),
                (BrowserSeedSource.override, 2, False, None, None, None, False),
                (BrowserSeedSource.picked, 2, False, None, None, None, False),
                (BrowserSeedSource.fresh, 2, False, None, None, None, False),
                (BrowserSeedSource.credential, 2, False, "explicit", None, None, False),
                (BrowserSeedSource.credential, 2, False, "forced", None, None, False),
                (BrowserSeedSource.credential, 2, False, None, "retained-cdp.example.test", None, False),
                (
                    BrowserSeedSource.credential,
                    2,
                    False,
                    None,
                    "retained-cdp.example.test",
                    "healthy-cdp.example.test",
                    True,
                ),
                (
                    BrowserSeedSource.own_memory,
                    2,
                    False,
                    None,
                    "retained-cdp.example.test",
                    "healthy-cdp.example.test",
                    True,
                ),
            ]
        ],
    ],
)
async def test_prepare_next_attempt_invalidates_only_rotated_credential_seed(
    sqlite_db: AgentDB,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    seed_source: BrowserSeedSource,
    pool_size: int,
    sequential: bool,
    retained_session: str | None,
    retained_address: str | None,
    replacement_address: str | None,
    resets_seed: bool,
) -> None:
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    now = datetime.now(UTC)
    retained_session_id = "pbs_retained" if retained_session else None
    run = _workflow_run_model(
        workflow_run_id="wr_seed",
        queued_at=now,
        status="failed",
        browser_session_id=None if retained_address else retained_session_id or "pbs_unpinned",
    )
    run.browser_address = retained_address
    run.browser_profile_id = "bp_a"
    run.browser_seed_source = seed_source
    run.browser_sink_profile_id = "bp_sink_a"
    credential_ids = ["cred_a", "cred_b"][:pool_size]
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(
            [
                run,
                WorkflowModel(
                    workflow_id="wf_test",
                    workflow_permanent_id="wpid_test",
                    organization_id="org_test",
                    title="Workflow",
                    workflow_definition={
                        "blocks": [],
                        "parameters": [
                            {
                                "parameter_type": "credential",
                                "key": "login",
                                "credential_parameter_id": "cp_login",
                                "workflow_id": "wf_test",
                                "created_at": now.isoformat(),
                                "modified_at": now.isoformat(),
                                "credential_id": "cred_a",
                                "credential_ids": credential_ids,
                                "selection_strategy": strategy,
                            }
                        ],
                    },
                ),
                WorkflowRunAttemptModel(
                    workflow_run_id="wr_seed",
                    organization_id="org_test",
                    attempt_number=1,
                    status="failed",
                    retry_decision="retry",
                    pinned_browser_session_id=retained_session_id
                    if retained_session in ("explicit", "forced")
                    else None,
                ),
                WorkflowRunCredentialSelectionModel(
                    workflow_run_id="wr_seed",
                    organization_id="org_test",
                    workflow_permanent_id="wpid_test",
                    parameter_key="login",
                    credential_id="cred_a",
                ),
                *[
                    CredentialModel(
                        credential_id=credential_id,
                        organization_id="org_test",
                        name=credential_id,
                        credential_type="password",
                        run_sequentially=sequential,
                    )
                    for credential_id in credential_ids
                ],
            ]
        )
        await session.commit()

    attempts = await sqlite_db.workflow_run_attempts.get_attempts("wr_seed")
    preparation = await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id="wr_seed",
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=attempts[0].pinned_browser_session_id,
        clear_browser_address=False,
        replacement_browser_address=replacement_address,
    )

    assert preparation.status == "inserted"
    assert preparation.pinned_browser_session_id == retained_session_id
    reopened = await sqlite_db.workflow_runs.get_workflow_run("wr_seed", "org_test")
    assert reopened is not None
    assert reopened.browser_session_id == retained_session_id
    assert reopened.browser_address == (replacement_address or retained_address)
    # A retry that moved to another host has no cookies to keep paired, so it rotates like an unpinned retry.
    rotates = (
        pool_size == 2 and not sequential and not retained_session and (not retained_address or replacement_address)
    )
    selected = await sqlite_db.workflow_run_credential_selections.get_selection("wr_seed", "login")
    assert selected == ("cred_b" if rotates else "cred_a")
    actual_seed = (reopened.browser_profile_id, reopened.browser_seed_source, reopened.browser_sink_profile_id)
    assert actual_seed == ((None, None, None) if resets_seed else ("bp_a", seed_source, "bp_sink_a"))
    if resets_seed:
        async with sqlite_db.Session() as session:
            completed_attempt = await session.get(WorkflowRunAttemptModel, ("wr_seed", 1))
        assert completed_attempt is not None
        assert completed_attempt.browser_profile_id == "bp_a"


@pytest.mark.asyncio
async def test_list_stale_pending_retries_leaves_fresh_and_prepared_attempts_untouched(
    sqlite_db: AgentDB,
) -> None:
    now = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)
    stale = WorkflowRunAttemptModel(
        workflow_run_id="wr_stale_retry",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now - timedelta(seconds=601),
    )
    fresh = WorkflowRunAttemptModel(
        workflow_run_id="wr_fresh_retry",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now - timedelta(seconds=599),
    )
    prepared = WorkflowRunAttemptModel(
        workflow_run_id="wr_prepared_retry",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now - timedelta(seconds=601),
        next_attempt_prepared_at=now - timedelta(seconds=600),
    )
    async with sqlite_db.Session() as session:
        session.add_all([stale, fresh, prepared])
        await session.commit()

    attempts = await sqlite_db.workflow_run_attempts.list_stale_pending_retries(
        now - timedelta(seconds=600),
    )

    assert [attempt.workflow_run_id for attempt in attempts] == ["wr_stale_retry"]


@pytest.mark.asyncio
async def test_abandonment_skips_a_pending_retry_with_a_young_side_effects_lease(
    sqlite_db: AgentDB,
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    young_claim = now - timedelta(seconds=LEASE_TAKEOVER_SECONDS - 1)
    old_claim = now - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1)
    young = WorkflowRunAttemptModel(
        workflow_run_id="wr_young_lease",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1),
        side_effects_released_at=young_claim,
    )
    old = WorkflowRunAttemptModel(
        workflow_run_id="wr_old_lease",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1),
        side_effects_released_at=old_claim,
    )
    async with sqlite_db.Session() as session:
        session.add_all([young, old])
        await session.commit()

    skipped = await sqlite_db.workflow_run_attempts.revoke_or_abandon_attempt(
        workflow_run_id="wr_young_lease",
        attempt_number=1,
        decision="abandoned",
        reason="stale_retry",
        lease_takeover_seconds=LEASE_TAKEOVER_SECONDS,
    )
    abandoned = await sqlite_db.workflow_run_attempts.revoke_or_abandon_attempt(
        workflow_run_id="wr_old_lease",
        attempt_number=1,
        decision="abandoned",
        reason="stale_retry",
        lease_takeover_seconds=LEASE_TAKEOVER_SECONDS,
    )

    assert skipped is None
    assert abandoned is not None
    assert abandoned.retry_decision == "abandoned"
    assert abandoned.side_effects_released_at is None
    async with sqlite_db.Session() as session:
        unchanged = await session.get(WorkflowRunAttemptModel, ("wr_young_lease", 1))
        assert unchanged is not None
        assert unchanged.retry_decision == "retry"
        assert unchanged.side_effects_released_at == young_claim


@pytest.mark.asyncio
async def test_side_effect_claim_after_abandonment_requires_the_expected_retry_decision(
    sqlite_db: AgentDB,
) -> None:
    attempt = WorkflowRunAttemptModel(
        workflow_run_id="wr_claim_after_abandonment",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
    )
    async with sqlite_db.Session() as session:
        session.add(attempt)
        await session.commit()

    abandoned = await sqlite_db.workflow_run_attempts.revoke_or_abandon_attempt(
        workflow_run_id="wr_claim_after_abandonment",
        attempt_number=1,
        decision="abandoned",
        reason="stale_retry",
        lease_takeover_seconds=LEASE_TAKEOVER_SECONDS,
    )
    claim = await sqlite_db.workflow_run_attempts.claim_attempt_side_effects(
        workflow_run_id="wr_claim_after_abandonment",
        attempt_number=1,
        kind="interim",
        expected_retry_decision="retry",
    )

    assert abandoned is not None
    assert claim is None


@pytest.mark.asyncio
async def test_reopened_retry_is_ordered_after_delay_admitted_lane_occupant(sqlite_db: AgentDB) -> None:
    now = datetime.now(UTC)
    occupant_queued_at = now + timedelta(hours=1)
    retry_run = _workflow_run_model(
        workflow_run_id="wr_retry_lane",
        queued_at=now - timedelta(hours=2),
        browser_session_id="pbs_shared",
        status=WorkflowRunStatus.failed.value,
    )
    delay_occupant = _workflow_run_model(
        workflow_run_id="wr_delay_occupant",
        queued_at=occupant_queued_at,
        browser_session_id="pbs_shared",
    )
    attempt = WorkflowRunAttemptModel(
        workflow_run_id="wr_retry_lane",
        attempt_number=1,
        organization_id="org_test",
        status=WorkflowRunStatus.failed.value,
        retry_decision="retry",
        next_attempt_at=now,
    )
    async with sqlite_db.Session() as session:
        session.add_all([retry_run, delay_occupant, attempt])
        await session.commit()

    preparation = await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id="wr_retry_lane",
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id="pbs_shared",
        clear_browser_address=False,
    )

    assert preparation.status == "inserted"
    assert preparation.serialized_identity is True
    async with sqlite_db.Session() as session:
        reopened = await session.get(WorkflowRunModel, "wr_retry_lane")
        assert reopened is not None
        assert reopened.queued_at is not None
        assert reopened.queued_at > occupant_queued_at.replace(tzinfo=None)
    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_retry_lane")
    assert blocker is not None
    assert blocker.workflow_run_id == "wr_delay_occupant"


@pytest.mark.asyncio
async def test_credential_gate_crosses_workflows_and_respects_scope_and_status(sqlite_db: AgentDB) -> None:
    # The three excluded peers (other-org / completed / disjoint-credential) are stamped strictly
    # EARLIER than the legitimate blocker, so if the org-scope, non-terminal-status, or credential
    # exact-equality predicate regressed, that peer would sort first and become the returned blocker.
    # The `blocker == wr_a_overlap` assertion is therefore falsifiable for each predicate, not an
    # artifact of the strict (queued_at, workflow_run_id) total order.
    early_at = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    mid_at = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    probe_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        # wf_seq is run_sequentially, so its runs serialize whole-workflow even with a disjoint cred.
        session.add(
            WorkflowModel(
                workflow_id="wf_seq",
                workflow_permanent_id="wpid_ws",
                title="seq",
                workflow_definition={},
                run_sequentially=True,
            )
        )
        session.add_all(
            [
                # Excluded peers, each strictly earlier than wr_a_overlap so a broken predicate surfaces here.
                _credential_run(
                    "wr_other_org",
                    early_at,
                    "cred_a",
                    workflow_permanent_id="wpid_other",
                    organization_id="org_other",
                ),
                _credential_run(
                    "wr_completed",
                    early_at,
                    "cred_a",
                    workflow_permanent_id="wpid_other",
                    status=WorkflowRunStatus.completed.value,
                ),
                _credential_run("wr_disjoint", early_at, "cred_b", workflow_permanent_id="wpid_other"),
                # The one legitimate cross-workflow same-credential blocker.
                _credential_run("wr_a_overlap", mid_at, "cred_a", workflow_permanent_id="wpid_other"),
                _credential_run("wr_b_self", probe_at, "cred_a"),
                # Disjoint-credential peers that must still serialize via a shared sequential_key or a
                # run_sequentially workflow: the credential lane composes with the legacy lanes.
                _credential_run("wr_key_prior", mid_at, "cred_x", workflow_permanent_id="wpid_key", sequential_key="K"),
                _workflow_run_model(
                    workflow_run_id="wr_key_plain_session",
                    queued_at=early_at,
                    workflow_permanent_id="wpid_key",
                    sequential_key="K",
                    browser_session_id="pbs_key_plain",
                ),
                _credential_run(
                    "wr_key_self", probe_at, "cred_y", workflow_permanent_id="wpid_key", sequential_key="K"
                ),
                # A plain browser-session occupant belongs only to its session lane and must not
                # displace the real whole-workflow predecessor for a credential-composed probe.
                _workflow_run_model(
                    workflow_run_id="wr_ws_plain_session",
                    queued_at=early_at,
                    workflow_permanent_id="wpid_ws",
                    workflow_id="wf_seq",
                    browser_session_id="pbs_plain",
                ),
                _credential_run("wr_ws_prior", mid_at, "cred_p", workflow_permanent_id="wpid_ws", workflow_id="wf_seq"),
                _credential_run(
                    "wr_ws_self", probe_at, "cred_q", workflow_permanent_id="wpid_ws", workflow_id="wf_seq"
                ),
            ]
        )
        await session.commit()

    # Same credential + same org + different workflow blocks; disjoint / other-org / completed do not,
    # even though all three are strictly earlier than both the probe and the legitimate blocker.
    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_b_self")
    assert blocker is not None
    assert blocker.workflow_run_id == "wr_a_overlap"
    # A disjoint credential still blocks via a shared manual key ...
    key_blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_key_self")
    assert key_blocker is not None and key_blocker.workflow_run_id == "wr_key_prior"
    # ... and via a run_sequentially workflow.
    ws_blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_ws_self")
    assert ws_blocker is not None and ws_blocker.workflow_run_id == "wr_ws_prior"

    async with sqlite_db.Session() as session:
        overlap = await session.get(WorkflowRunModel, "wr_a_overlap")
        assert overlap is not None
        overlap.status = WorkflowRunStatus.canceled.value
        await session.commit()

    # With the only legitimate blocker canceled, the strictly-earlier excluded peers still do not block.
    assert await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_b_self") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer_credential, peer_kwargs, guard",
    [
        ("cred_other", {"workflow_permanent_id": "wpid_other"}, "credential exact-equality"),
        ("cred_self", {"organization_id": "org_other"}, "org scoping"),
        ("cred_self", {"status": WorkflowRunStatus.completed.value}, "non-terminal status"),
    ],
)
async def test_credential_gate_excludes_earlier_non_matching_peer(
    sqlite_db: AgentDB, peer_credential: str, peer_kwargs: dict[str, Any], guard: str
) -> None:
    # A single earlier peer that shares the credential lane in every dimension but the one under test.
    # Because it is strictly earlier than the probe, a regression in the org-scope, non-terminal-status,
    # or credential exact-equality predicate would return it as the blocker — so `is None` here is a
    # falsifiable proof that the guarding predicate fires, not a total-ordering artifact.
    earlier = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add(
            _credential_run("wr_peer_earlier", earlier, peer_credential, browser_session_id=None, **peer_kwargs)
        )
        session.add(_credential_run("wr_probe_later", later, "cred_self", browser_session_id=None))
        await session.commit()

    assert await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_probe_later") is None, guard


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "debug_session_id, expected_blocker",
    [
        # A debug run is excluded from browser-session serialization at enqueue
        # (is_browser_session_workflow is False when debug_session_id is set), so the credential branch
        # must not re-add the browser-session lane for it — it gates only on its credential.
        ("dbg_1", None),
        # A non-debug credential run sharing the session still composes the browser-session lane.
        (None, "wr_session_peer"),
    ],
)
async def test_credential_gate_browser_session_lane_honors_debug_exclusion(
    sqlite_db: AgentDB, debug_session_id: str | None, expected_blocker: str | None
) -> None:
    earlier = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    later = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add(
            _credential_run(
                "wr_session_peer",
                earlier,
                "cred_other",
                browser_session_id="pbs_shared",
                workflow_permanent_id="wpid_other",
            )
        )
        session.add(
            _credential_run(
                "wr_probe",
                later,
                "cred_self",
                browser_session_id="pbs_shared",
                debug_session_id=debug_session_id,
                workflow_permanent_id="wpid_debug",
            )
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_probe")
    assert (blocker.workflow_run_id if blocker else None) == expected_blocker


@pytest.mark.asyncio
async def test_get_workflow_run_preserves_sequential_credential_id(sqlite_db: AgentDB) -> None:
    queued_at = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_seq_snapshot",
                queued_at=queued_at,
                sequential_credential_id="cred_a",
            )
        )
        await session.commit()

    # The enqueue executor and scheduled-setup activity read this identity off the
    # converted schema to arm credential serialization; it must survive conversion.
    fetched = await sqlite_db.workflow_runs.get_workflow_run("wr_seq_snapshot", organization_id="org_test")
    assert fetched is not None
    assert fetched.sequential_credential_id == "cred_a"


@pytest.mark.asyncio
async def test_composed_credential_queued_at_advances_past_cross_lane_publication_despite_clock_skew(
    sqlite_db: AgentDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior_ticket = datetime(2099, 1, 1, tzinfo=timezone.utc)
    skewed_host_clock = datetime(2000, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "skyvern.forge.sdk.db.repositories.workflow_runs.naive_utc_now",
        lambda: skewed_host_clock.replace(tzinfo=None),
    )
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_first_publisher",
                    status=WorkflowRunStatus.created.value,
                    queued_at=None,
                    sequential_key="shared_lane",
                ),
                _workflow_run_model(
                    workflow_run_id="wr_second_publisher",
                    status=WorkflowRunStatus.created.value,
                    queued_at=None,
                    sequential_credential_id="cred_skew",
                ),
            ]
        )
        await session.commit()

    publication_lock = asyncio.Lock()
    first_published = asyncio.Event()

    async def publish_first() -> None:
        async with publication_lock:
            await sqlite_db.workflow_runs.update_workflow_run(
                "wr_first_publisher",
                status=WorkflowRunStatus.queued,
                queued_at=prior_ticket,
            )
            first_published.set()

    async def publish_second() -> Any:
        await first_published.wait()
        async with publication_lock:
            return await sqlite_db.workflow_runs.update_workflow_run(
                "wr_second_publisher",
                status=WorkflowRunStatus.queued,
            )

    _, second = await asyncio.gather(publish_first(), publish_second())

    assert second.queued_at is not None
    assert second.queued_at > prior_ticket.replace(tzinfo=None)


def _task_run_model(
    *,
    run_id: str,
    created_at: datetime,
    workflow_permanent_id: str | None,
    task_run_type: str = RunType.workflow_run.value,
    status: str = WorkflowRunStatus.completed.value,
) -> TaskRunModel:
    return TaskRunModel(
        task_run_id=f"tr_{run_id}",
        organization_id="org_test",
        task_run_type=task_run_type,
        run_id=run_id,
        status=status,
        workflow_permanent_id=workflow_permanent_id,
        created_at=created_at,
        modified_at=created_at,
    )


def _persistent_browser_session_model(
    *,
    persistent_browser_session_id: str,
    runnable_type: str | None = FORCED_WORKFLOW_SESSION_RUNNABLE_TYPE,
) -> PersistentBrowserSessionModel:
    now = datetime.now(tz=timezone.utc)
    return PersistentBrowserSessionModel(
        persistent_browser_session_id=persistent_browser_session_id,
        organization_id="org_test",
        runnable_type=runnable_type,
        created_at=now,
        modified_at=now,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_elsewhere", [False, True])
async def test_forced_session_link_commits_only_with_its_first_attempt_pin(
    sqlite_db: AgentDB, pinned_elsewhere: bool
) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_forced",
                queued_at=datetime(2026, 10, 30, tzinfo=timezone.utc),
                status=WorkflowRunStatus.running.value,
            )
        )
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id="wr_forced",
                organization_id="org_test",
                attempt_number=1,
                status="running",
                pinned_browser_session_id="pbs_other" if pinned_elsewhere else None,
            )
        )
        session.add(_persistent_browser_session_model(persistent_browser_session_id="pbs_forced"))
        await session.commit()

    linked = await sqlite_db.workflow_runs.link_browser_session_for_dispatch(
        workflow_run_id="wr_forced",
        organization_id="org_test",
        browser_session_id="pbs_forced",
        attempt_number=1,
        dispatch_claim_started_at=None,
        expected_browser_session_id=None,
        pin_first_attempt=True,
    )

    run = await sqlite_db.workflow_runs.get_workflow_run("wr_forced", "org_test")
    (attempt,) = await sqlite_db.workflow_run_attempts.get_attempts("wr_forced")
    # A linked run whose first attempt is unpinned would let a later retry drop its forced session.
    assert run is not None
    assert (linked, run.browser_session_id, attempt.pinned_browser_session_id) == (
        (False, None, "pbs_other") if pinned_elsewhere else (True, "pbs_forced", "pbs_forced")
    )


# ── Infra-failure attribution write path (SKY-16588) ──────────────────────────

_ATTR_QUEUED_AT = datetime(2026, 9, 19, tzinfo=timezone.utc)


async def _read_failure_attribution(sqlite_db: AgentDB, workflow_run_id: str) -> Any:
    async with sqlite_db.Session() as session:
        row = (await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))).one()
        return row.failure_attribution


async def _failure_attribution_is_sql_null(sqlite_db: AgentDB, workflow_run_id: str) -> bool:
    """SQL-grain check: distinguishes real SQL NULL from the JSON token 'null'.

    ORM ``is None`` cannot tell them apart, but downstream readers and ``IS NULL`` predicates can.
    """
    async with sqlite_db.Session() as session:
        result = await session.execute(
            text("SELECT failure_attribution IS NULL FROM workflow_runs WHERE workflow_run_id = :wr"),
            {"wr": workflow_run_id},
        )
        return bool(result.scalar_one())


_ATTRIBUTION_LEAK_CANARY = "SYNTHETIC_ATTRIBUTION_LEAK_CANARY"
_EXPLICIT_PROXY_CATEGORY = [
    {
        "category": FailureCategory.PROXY_ERROR.value,
        "confidence_float": 0.95,
        "evidence_source": "exception_type",
        "reasoning": _ATTRIBUTION_LEAK_CANARY,
        "reason_code": _ATTRIBUTION_LEAK_CANARY,
    }
]


def _assert_failure_classified_event(
    logs: list[EventDict],
    workflow_run_id: str,
    resolved_category: list[dict] | None,
    category_source: str,
) -> dict[str, Any]:
    events = [entry for entry in logs if entry["event"] == "Workflow run failure classified"]
    assert len(events) == 1
    event = events[0]
    assert "failure_attribution" in event
    attribution = event["failure_attribution"]
    assert attribution == derive_failure_attribution(resolved_category)
    assert {key: value for key, value in event.items() if key != "failure_attribution"} == {
        "event": "Workflow run failure classified",
        "log_level": "info",
        "workflow_run_id": workflow_run_id,
        "failure_category": resolved_category,
        "primary_failure_category": resolved_category[0]["category"] if resolved_category else None,
        "failure_category_source": category_source,
    }
    mandatory_keys = {
        "schema_version",
        "classifier_version",
        "failure_category",
        "primary_infra_component",
        "evidence_source",
        "heuristic_confidence",
    }
    assert set(attribution) in (mandatory_keys, mandatory_keys | {"reason_code"})
    assert _ATTRIBUTION_LEAK_CANARY not in json.dumps(attribution, allow_nan=False)
    return attribution


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, failure_reason, explicit_category, expected_component",
    [
        pytest.param(
            WorkflowRunStatus.failed,
            f"browser context closed {_ATTRIBUTION_LEAK_CANARY}",
            _EXPLICIT_PROXY_CATEGORY,
            "proxy",
            id="failed-explicit",
        ),
        pytest.param(
            WorkflowRunStatus.failed,
            f"No proxy available {_ATTRIBUTION_LEAK_CANARY}",
            None,
            "proxy",
            id="failed-automatic",
        ),
        pytest.param(WorkflowRunStatus.failed, None, None, "unattributed", id="failed-unattributed"),
        pytest.param(
            WorkflowRunStatus.terminated,
            f"secure codeblock runner is unavailable {_ATTRIBUTION_LEAK_CANARY}",
            None,
            "codeblock",
            id="terminated",
        ),
        pytest.param(
            WorkflowRunStatus.timed_out,
            f"heartbeat timeout {_ATTRIBUTION_LEAK_CANARY}",
            None,
            "worker",
            id="timed-out",
        ),
    ],
)
async def test_terminal_failure_event_matches_persisted_attribution(
    sqlite_db: AgentDB,
    monkeypatch: pytest.MonkeyPatch,
    status: WorkflowRunStatus,
    failure_reason: str | None,
    explicit_category: list[dict] | None,
    expected_component: str,
) -> None:
    workflow_run_id = "wr_terminal_event"
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=workflow_run_id,
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.running.value,
            )
        )
        await session.commit()
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    service = workflow_service_module.WorkflowService()
    # Exclude unrelated telemetry/hooks; classification, terminal CAS, and persistence stay real.
    monkeypatch.setattr(service, "_after_workflow_run_status_write", AsyncMock())

    with capture_logs() as logs:
        if status == WorkflowRunStatus.timed_out:
            result = await service.mark_workflow_run_as_timed_out(workflow_run_id, failure_reason)
        elif status == WorkflowRunStatus.terminated:
            result = await service.mark_workflow_run_as_terminated(
                workflow_run_id, failure_reason, failure_category=explicit_category
            )
        else:
            result = await service.mark_workflow_run_as_failed(
                workflow_run_id, failure_reason, failure_category=explicit_category
            )

    resolved_category = (
        explicit_category
        if explicit_category is not None
        else classify_from_failure_reason(failure_reason, fallback_to_unknown=status != WorkflowRunStatus.terminated)
    )
    attribution = _assert_failure_classified_event(
        logs,
        workflow_run_id,
        resolved_category,
        "inherited_from_task" if explicit_category is not None else "code_level",
    )
    assert attribution["primary_infra_component"] == expected_component
    assert await _read_failure_attribution(sqlite_db, workflow_run_id) == attribution
    assert not await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)
    assert result.status == status
    assert result.failure_category == resolved_category
    assert result.failure_reason == failure_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("late_status", [WorkflowRunStatus.failed, WorkflowRunStatus.timed_out])
async def test_late_failure_event_keeps_persisted_first_writer_attribution(
    sqlite_db: AgentDB, monkeypatch: pytest.MonkeyPatch, late_status: WorkflowRunStatus
) -> None:
    workflow_run_id = "wr_late_terminal_event"
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=workflow_run_id,
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.running.value,
            )
        )
        await session.commit()
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    service = workflow_service_module.WorkflowService()
    monkeypatch.setattr(service, "_after_workflow_run_status_write", AsyncMock())

    with capture_logs() as first_logs:
        await service.mark_workflow_run_as_failed(
            workflow_run_id, _ATTRIBUTION_LEAK_CANARY, failure_category=_EXPLICIT_PROXY_CATEGORY
        )
    winner = _assert_failure_classified_event(
        first_logs, workflow_run_id, _EXPLICIT_PROXY_CATEGORY, "inherited_from_task"
    )
    assert await _read_failure_attribution(sqlite_db, workflow_run_id) == winner

    late_reason = f"browser context closed {_ATTRIBUTION_LEAK_CANARY}"
    with capture_logs() as late_logs:
        if late_status == WorkflowRunStatus.timed_out:
            result = await service.mark_workflow_run_as_timed_out(workflow_run_id, late_reason)
        else:
            result = await service.mark_workflow_run_as_failed(workflow_run_id, late_reason)
    late_attribution = _assert_failure_classified_event(
        late_logs, workflow_run_id, classify_from_failure_reason(late_reason, fallback_to_unknown=True), "code_level"
    )
    assert late_attribution != winner
    assert result.status == WorkflowRunStatus.failed
    assert await _read_failure_attribution(sqlite_db, workflow_run_id) == winner


@pytest.mark.asyncio
async def test_failed_terminal_write_persists_infra_attribution(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_attr_failed",
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.created.value,
            )
        )
        await session.commit()

    failure_category = classify_from_failure_reason("No proxy available for this run", fallback_to_unknown=True)
    await sqlite_db.workflow_runs.update_workflow_run(
        "wr_attr_failed",
        status=WorkflowRunStatus.failed,
        failure_reason="No proxy available for this run",
        failure_category=failure_category,
    )

    doc = await _read_failure_attribution(sqlite_db, "wr_attr_failed")
    assert doc is not None
    assert doc["primary_infra_component"] == "proxy"
    assert doc["failure_category"] == "PROXY_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "exception_name", "reason_code", "evidence_source"),
    [
        ("Timeout exceeded on locator.wait_for", None, "locator_wait_for_timeout", "reason_code"),
        ("Waiting for locator('#submit')", "TimeoutError", "locator_wait_for_timeout", "reason_code"),
        (
            "Secure CodeBlock runner is unavailable",
            None,
            "secure_codeblock_runner_unavailable",
            "reason_code",
        ),
        (
            "CodeBlock inputs exhausted the sandbox memory limit before the block started",
            None,
            "secure_codeblock_input_memory_limit",
            "reason_code",
        ),
        (
            "Secure CodeBlock runner failed before completing",
            None,
            "secure_codeblock_runner_internal",
            "reason_code",
        ),
        ("Secure CodeBlock sandbox process exited", None, "secure_codeblock_sandbox_exited", "reason_code"),
        (
            "CodeBlock runner is already executing another CodeBlock",
            None,
            "secure_codeblock_runner_busy",
            "reason_code",
        ),
        ("Captcha required", None, None, "keyword_only"),
        (None, "NoProxyAvailable", None, "exception_type"),
        ("Timeout while loading the page", None, None, "keyword_match"),
    ],
)
async def test_classifier_provenance_round_trips_through_terminal_write(
    sqlite_db: AgentDB,
    reason: str | None,
    exception_name: str | None,
    reason_code: str | None,
    evidence_source: str,
) -> None:
    workflow_run_id = "wr_attr_provenance"
    async with sqlite_db.Session() as session:
        session.add(_workflow_run_model(workflow_run_id=workflow_run_id, queued_at=_ATTR_QUEUED_AT))
        await session.commit()

    failure_reason = f"{reason or ''}; synthetic-private-marker"
    category = classify_from_failure_reason(failure_reason, exception_name=exception_name)
    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id,
        status=WorkflowRunStatus.failed,
        failure_reason=failure_reason,
        failure_category=category,
    )

    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc["evidence_source"] == evidence_source
    assert doc.get("reason_code") == reason_code
    assert doc["classifier_version"] == CLASSIFIER_VERSION
    encoded = json.dumps(doc, allow_nan=False)
    assert json.loads(encoded) == doc
    assert "synthetic-private-marker" not in encoded


@pytest.mark.asyncio
async def test_budget_exhaustion_producer_persists_non_infra_attribution(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_budget"
    async with sqlite_db.Session() as session:
        session.add(_workflow_run_model(workflow_run_id=workflow_run_id, queued_at=_ATTR_QUEUED_AT))
        await session.commit()

    outcome = LoopOutcome(status="budget_exhausted", reason="Unfinished", cap_trip="max_turns (40) reached")
    category = _v3_failure_category(
        outcome, task_status=TaskStatus.failed, rejection_guard=None, missing_extraction=False
    )
    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id, status=WorkflowRunStatus.failed, failure_category=category
    )

    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc["failure_category"] == "BUDGET_EXHAUSTED"
    assert doc["primary_infra_component"] == "non_infra"
    assert doc["heuristic_confidence"] == 1.0
    assert doc["evidence_source"] == "code_level"


@pytest.mark.asyncio
@pytest.mark.parametrize("late_status", [WorkflowRunStatus.failed, WorkflowRunStatus.completed])
async def test_stale_terminal_writer_updates_attribution_atomically(
    sqlite_db: AgentDB,
    sqlite_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    late_status: WorkflowRunStatus,
) -> None:
    workflow_run_id = f"wr_attr_stale_{late_status.value}"
    async with sqlite_db.Session() as session:
        session.add(_workflow_run_model(workflow_run_id=workflow_run_id, queued_at=_ATTR_QUEUED_AT))
        await session.commit()

    snapshot_loaded = asyncio.Event()
    winner_committed = asyncio.Event()
    async with async_sessionmaker(sqlite_engine, expire_on_commit=False)() as stale_session:
        original_scalars = stale_session.scalars

        async def pause_after_read(*args: Any, **kwargs: Any) -> Any:
            result = await original_scalars(*args, **kwargs)
            snapshot_loaded.set()
            await asyncio.wait_for(winner_committed.wait(), timeout=5)
            return result

        monkeypatch.setattr(stale_session, "scalars", pause_after_read)
        stale_repository = WorkflowRunsRepository(
            session_factory=lambda: stale_session, dialect_name=sqlite_engine.dialect.name
        )
        loser = asyncio.create_task(
            stale_repository.update_workflow_run(
                workflow_run_id,
                status=late_status,
                failure_reason="browser context closed",
                failure_category=classify_from_failure_reason("browser context closed"),
            )
        )
        try:
            await asyncio.wait_for(snapshot_loaded.wait(), timeout=5)
            await sqlite_db.workflow_runs.update_workflow_run(
                workflow_run_id,
                status=WorkflowRunStatus.failed,
                failure_category=classify_from_failure_reason("No proxy available"),
            )
        finally:
            winner_committed.set()
            await asyncio.wait_for(loser, timeout=5)

    async with sqlite_db.Session() as session:
        row = (await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))).one()
        assert row.status == late_status
        if late_status == WorkflowRunStatus.completed:
            assert row.failure_attribution is None
        else:
            assert row.failure_attribution["primary_infra_component"] == "proxy"
            assert row.failure_attribution["failure_category"] == "PROXY_ERROR"
        assert row.failure_reason == "browser context closed"
        assert row.failure_category[0]["category"] == "BROWSER_ERROR"
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id) == (
        late_status == WorkflowRunStatus.completed
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("supply_category", [True, False])
async def test_final_write_fills_attribution_despite_stale_nonnull_snapshot(
    sqlite_db: AgentDB,
    sqlite_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    supply_category: bool,
) -> None:
    # A legacy/no-attempt finalizer loads a row that still has attribution, then a concurrent
    # reset clears it to SQL NULL before this write commits. The write must still fill a real
    # document (via the flush-time COALESCE) rather than trusting its stale non-NULL snapshot.
    workflow_run_id = "wr_attr_stale_reset"
    async with sqlite_db.Session() as session:
        run = _workflow_run_model(
            workflow_run_id=workflow_run_id,
            queued_at=_ATTR_QUEUED_AT,
            failure_category=classify_from_failure_reason("browser context closed"),
        )
        run.failure_attribution = {
            "schema_version": 1,
            "classifier_version": 2,
            "failure_category": "BROWSER_ERROR",
            "primary_infra_component": "browser",
            "evidence_source": "exception_type",
            "heuristic_confidence": 1.0,
        }
        session.add(run)
        await session.commit()

    snapshot_loaded = asyncio.Event()
    reset_committed = asyncio.Event()
    async with async_sessionmaker(sqlite_engine, expire_on_commit=False)() as stale_session:
        original_scalars = stale_session.scalars

        async def pause_after_read(*args: Any, **kwargs: Any) -> Any:
            result = await original_scalars(*args, **kwargs)
            snapshot_loaded.set()
            await asyncio.wait_for(reset_committed.wait(), timeout=5)
            return result

        monkeypatch.setattr(stale_session, "scalars", pause_after_read)
        stale_repository = WorkflowRunsRepository(
            session_factory=lambda: stale_session, dialect_name=sqlite_engine.dialect.name
        )
        finalizer = asyncio.create_task(
            stale_repository.update_workflow_run(
                workflow_run_id,
                status=WorkflowRunStatus.failed,
                failure_reason="No proxy available",
                failure_category=classify_from_failure_reason("No proxy available") if supply_category else None,
            )
        )
        try:
            await asyncio.wait_for(snapshot_loaded.wait(), timeout=5)
            await sqlite_db.workflow_runs.update_workflow_run(workflow_run_id, status=WorkflowRunStatus.created)
            assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)
            async with sqlite_db.Session() as session:
                reset = await session.get(WorkflowRunModel, workflow_run_id)
                assert reset.status == WorkflowRunStatus.created
                assert reset.failure_category is None
        finally:
            reset_committed.set()
            await asyncio.wait_for(finalizer, timeout=5)

    async with sqlite_db.Session() as session:
        row = (await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))).one()
        assert row.status == WorkflowRunStatus.failed
        assert row.failure_attribution is not None
        assert row.failure_attribution["primary_infra_component"] == ("proxy" if supply_category else "unattributed")
        assert row.failure_attribution["failure_category"] == ("PROXY_ERROR" if supply_category else None)
        if not supply_category:
            assert row.failure_attribution["evidence_source"] == "none"
            assert row.failure_attribution["heuristic_confidence"] == 0.0
            assert (
                await session.execute(
                    text("SELECT failure_category IS NULL FROM workflow_runs WHERE workflow_run_id = :wr"),
                    {"wr": workflow_run_id},
                )
            ).scalar_one()
    assert not await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_completed_run_leaves_attribution_null(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_attr_done",
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.running.value,
            )
        )
        await session.commit()

    await sqlite_db.workflow_runs.update_workflow_run("wr_attr_done", status=WorkflowRunStatus.completed)

    assert await _read_failure_attribution(sqlite_db, "wr_attr_done") is None


@pytest.mark.asyncio
async def test_if_not_final_completed_clears_stale_attribution(sqlite_db: AgentDB) -> None:
    # A completed CAS winner via update_workflow_run_if_not_final (e.g. an old completion
    # finalizer winning during a reset window) must clear any lingering attribution, matching
    # update_workflow_run. Otherwise a completed run keeps a prior failure's attribution.
    workflow_run_id = "wr_attr_ifnf_completed"
    async with sqlite_db.Session() as session:
        run = _workflow_run_model(
            workflow_run_id=workflow_run_id,
            queued_at=_ATTR_QUEUED_AT,
            status=WorkflowRunStatus.running.value,
        )
        run.failure_attribution = {
            "schema_version": 1,
            "classifier_version": 2,
            "failure_category": "BROWSER_ERROR",
            "primary_infra_component": "browser",
            "evidence_source": "exception_type",
            "heuristic_confidence": 1.0,
        }
        session.add(run)
        await session.commit()

    updated = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id=workflow_run_id,
        status=WorkflowRunStatus.completed,
    )
    assert updated is not None

    async with sqlite_db.Session() as session:
        row = await session.get(WorkflowRunModel, workflow_run_id)
        assert row.status == WorkflowRunStatus.completed.value
        assert row.failure_attribution is None
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_late_completion_clears_existing_failure_attribution(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_late_completion"
    async with sqlite_db.Session() as session:
        session.add(_workflow_run_model(workflow_run_id=workflow_run_id, queued_at=_ATTR_QUEUED_AT))
        await session.commit()

    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id,
        status=WorkflowRunStatus.failed,
        failure_category=classify_from_failure_reason("No proxy available"),
    )
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"
    # Legacy runs without attempt rows fall back to the unconditional updater after this CAS loses.
    assert (
        await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
            workflow_run_id, status=WorkflowRunStatus.completed
        )
        is None
    )
    completed = await sqlite_db.workflow_runs.update_workflow_run(workflow_run_id, status=WorkflowRunStatus.completed)

    assert completed.status == WorkflowRunStatus.completed
    assert completed.failure_category is not None
    assert completed.failure_category[0]["category"] == "PROXY_ERROR"
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_canceled_if_not_final_writes_unattributed_document(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_attr_canceled",
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.created.value,
            )
        )
        await session.commit()

    updated = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id="wr_attr_canceled",
        status=WorkflowRunStatus.canceled,
        failure_reason="canceled by operator",
    )
    assert updated is not None

    doc = await _read_failure_attribution(sqlite_db, "wr_attr_canceled")
    assert doc is not None
    assert doc["primary_infra_component"] == "unattributed"


@pytest.mark.asyncio
async def test_if_not_final_cas_loser_cannot_change_attribution(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_attr_cas",
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.created.value,
            )
        )
        await session.commit()

    failure_category = classify_from_failure_reason("No proxy available for this run", fallback_to_unknown=True)
    winner = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id="wr_attr_cas",
        status=WorkflowRunStatus.failed,
        failure_reason="No proxy available for this run",
        failure_category=failure_category,
    )
    assert winner is not None

    # The row is already terminal, so this late cancel is a no-op and must not clobber.
    loser = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id="wr_attr_cas",
        status=WorkflowRunStatus.canceled,
    )
    assert loser is None

    doc = await _read_failure_attribution(sqlite_db, "wr_attr_cas")
    assert doc["primary_infra_component"] == "proxy"


@pytest.mark.asyncio
async def test_if_not_final_queued_returns_the_written_row_on_one_checkout(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine
) -> None:
    created_at = datetime(2026, 10, 1, 12, 0)
    async with sqlite_db.Session() as session:
        run = _workflow_run_model(
            workflow_run_id="wr_returning_queued", queued_at=created_at, status=WorkflowRunStatus.created.value
        )
        run.queued_at = None
        session.add(run)
        await session.commit()

    statements, on_execute = _capture_sql(sqlite_engine)
    pool = sqlite_engine.sync_engine.pool
    checkouts: list[object] = []

    def on_checkout(*args: object) -> None:
        checkouts.append(args)

    event.listen(pool, "checkout", on_checkout)
    try:
        queued = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
            "wr_returning_queued", WorkflowRunStatus.queued, job_id="job_returning"
        )
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", on_execute)
        event.remove(pool, "checkout", on_checkout)

    assert queued is not None
    assert queued == await sqlite_db.workflow_runs.get_workflow_run("wr_returning_queued")
    assert queued.status == WorkflowRunStatus.queued
    assert queued.job_id == "job_returning"
    assert queued.queued_at is not None
    assert queued.modified_at > created_at
    # Only the pre-read that decides queued_at selects the run; the result comes from the UPDATE itself.
    assert sum(s.startswith("SELECT") and "FROM workflow_runs" in s for s in statements) == 1
    assert len(checkouts) == 1


@pytest.mark.asyncio
async def test_if_not_final_returns_the_terminal_row_and_none_once_final(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_returning_final",
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.queued.value,
            )
        )
        await session.commit()

    running = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        "wr_returning_final", WorkflowRunStatus.running
    )
    assert running is not None
    assert running == await sqlite_db.workflow_runs.get_workflow_run("wr_returning_final")
    assert running.started_at is not None

    # A caller's ambient session that already holds a stale copy of the row must not leak it into the result.
    async with sqlite_db.Session() as session:
        stale = await session.get(WorkflowRunModel, "wr_returning_final")
        assert stale is not None and stale.failure_reason is None
        # A Core write leaves the loaded copy untouched, as a concurrent writer would.
        await session.execute(
            text("UPDATE workflow_runs SET failure_reason = 'set elsewhere' WHERE workflow_run_id = :id"),
            {"id": "wr_returning_final"},
        )
        failed = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
            "wr_returning_final", WorkflowRunStatus.failed, failure_category=[{"category": "UNKNOWN"}]
        )
    fresh = await sqlite_db.workflow_runs.get_workflow_run("wr_returning_final")
    assert failed is not None
    assert failed == fresh
    assert failed.status == WorkflowRunStatus.failed
    assert failed.failure_reason == "set elsewhere"
    assert failed.started_at == running.started_at
    assert failed.finished_at is not None

    assert (
        await sqlite_db.workflow_runs.update_workflow_run_if_not_final("wr_returning_final", WorkflowRunStatus.canceled)
        is None
    )
    assert await sqlite_db.workflow_runs.get_workflow_run("wr_returning_final") == fresh


@pytest.mark.asyncio
async def test_if_not_final_latest_attempt_guard_returns_the_row_only_for_the_latest_attempt(
    sqlite_db: AgentDB,
) -> None:
    workflow_run_id = "wr_returning_attempts"
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=workflow_run_id, queued_at=_ATTR_QUEUED_AT, status=WorkflowRunStatus.running.value
            )
        )
        session.add_all(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=attempt_number,
                organization_id="org_test",
                status=WorkflowRunStatus.running.value,
            )
            for attempt_number in (1, 2)
        )
        await session.commit()
    before = await sqlite_db.workflow_runs.get_workflow_run(workflow_run_id)

    superseded = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id, WorkflowRunStatus.failed, require_latest_attempt_number=1
    )
    assert superseded is None
    assert await sqlite_db.workflow_runs.get_workflow_run(workflow_run_id) == before

    latest = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id, WorkflowRunStatus.failed, require_latest_attempt_number=2
    )
    assert latest is not None
    assert latest.status == WorkflowRunStatus.failed
    assert latest == await sqlite_db.workflow_runs.get_workflow_run(workflow_run_id)


def _make_repo_with_session(mock_workflow_run: MagicMock) -> tuple[WorkflowRunsRepository, AsyncMock]:
    scalars_result = MagicMock()
    scalars_result.one.return_value = mock_workflow_run

    execute_result = MagicMock()
    execute_result.scalar_one_or_none.return_value = mock_workflow_run.workflow_run_id

    session = AsyncMock()
    session.execute = AsyncMock(return_value=execute_result)
    session.scalars = AsyncMock(return_value=scalars_result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session))
    return repo, session


@pytest.mark.asyncio
async def test_preexisting_timeout_finish_only_updates_unfinished_timeout() -> None:
    mock_workflow_run = MagicMock()
    mock_workflow_run.workflow_run_id = "wr_test"
    repo, session = _make_repo_with_session(mock_workflow_run)

    failure_category = [{"category": "TIMEOUT"}]
    with (
        patch(
            "skyvern.forge.sdk.db.repositories.workflow_runs.save_workflow_run_logs",
            new=AsyncMock(),
        ),
        patch(
            "skyvern.forge.sdk.db.repositories.workflow_runs.convert_to_workflow_run",
            return_value=MagicMock(),
        ),
    ):
        await repo.finish_preexisting_timed_out_workflow_run(
            workflow_run_id="wr_test",
            failure_reason="workflow timed out",
            failure_category=failure_category,
        )

    statement = session.execute.await_args.args[0]
    statement_sql = str(statement)
    compiled_statement = statement.compile()
    statement_parameters = compiled_statement.params
    assert WorkflowRunStatus.timed_out.value in statement_parameters.values()
    assert "workflow_runs.finished_at IS NULL" in statement_sql
    assert "coalesce(workflow_runs.failure_reason" in statement_sql
    failure_category_binds = [bind for bind in compiled_statement.binds.values() if bind.value == failure_category]
    assert failure_category_binds
    assert all(not isinstance(bind.type, NullType) for bind in failure_category_binds)


@pytest.mark.asyncio
async def test_bulk_update_can_guard_status_and_returns_only_updated_ids(sqlite_db: AgentDB) -> None:
    execute_result = MagicMock()
    execute_result.scalars.return_value.all.return_value = ["wr_running"]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=execute_result)
    session.commit = AsyncMock()
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session))

    result = await repo.bulk_update_workflow_runs(
        workflow_run_ids=["wr_running", "wr_completed"],
        status=WorkflowRunStatus.timed_out,
        only_if_status_in=[WorkflowRunStatus.running],
    )

    statement = session.execute.await_args.args[0]
    statement_sql = str(statement)
    statement_parameters = statement.compile().params
    assert result == ["wr_running"]
    assert "workflow_runs.status IN" in statement_sql
    assert [WorkflowRunStatus.running.value] in statement_parameters.values()
    assert statement_parameters["finished_at"] is None
    assert statement_parameters["failure_reason"] is None
    # failure_category is cleared with SQL NULL (null(), not a bound Python None that a JSON
    # column stores as the token 'null'), so it renders as literal NULL and is not a bound param.
    assert "failure_category" not in statement_parameters
    assert "failure_category=NULL" in statement_sql.replace(" ", "")
    # failure_attribution is persisted atomically as a bounded provisional (unattributed)
    # document — not SQL NULL — so a stuck-run timeout never leaves permanent NULL if the per-run
    # repair does not run. It is therefore a bound parameter carrying that document.
    persisted_attribution = [
        v for v in statement_parameters.values() if isinstance(v, dict) and "primary_infra_component" in v
    ]
    assert persisted_attribution and persisted_attribution[0]["primary_infra_component"] == "unattributed"
    await _assert_bulk_update_queued_guard_claims_only_unstarted_strict_reservations(sqlite_db)


async def _assert_bulk_update_queued_guard_claims_only_unstarted_strict_reservations(sqlite_db: AgentDB) -> None:
    now = naive_utc_now()
    workflow_run_ids = ["wr_queued", "wr_reserved", "wr_started", "wr_ordinary_running"]
    queued = _workflow_run_model(workflow_run_id="wr_queued", queued_at=now)
    reserved = _workflow_run_model(
        workflow_run_id="wr_reserved",
        queued_at=now,
        status=WorkflowRunStatus.running.value,
    )
    reserved.otp_request_id = "otpr_reserved"
    started = _workflow_run_model(
        workflow_run_id="wr_started",
        queued_at=now,
        status=WorkflowRunStatus.running.value,
    )
    started.otp_request_id = "otpr_started"
    started.started_at = now
    ordinary_running = _workflow_run_model(
        workflow_run_id="wr_ordinary_running",
        queued_at=now,
        status=WorkflowRunStatus.running.value,
    )
    async with sqlite_db.Session() as session:
        session.add_all([queued, reserved, started, ordinary_running])
        await session.commit()

    updated = await sqlite_db.workflow_runs.bulk_update_workflow_runs(
        workflow_run_ids=workflow_run_ids,
        status=WorkflowRunStatus.timed_out,
        only_if_status_in=[WorkflowRunStatus.queued],
        include_strict_otp_reservations_as_queued=True,
    )

    assert set(updated) == {"wr_queued", "wr_reserved"}
    async with sqlite_db.Session() as session:
        rows = {
            row.workflow_run_id: row.status
            for row in (
                await session.scalars(
                    select(WorkflowRunModel).where(WorkflowRunModel.workflow_run_id.in_(workflow_run_ids))
                )
            ).all()
        }
    assert rows == {
        "wr_queued": WorkflowRunStatus.timed_out.value,
        "wr_reserved": WorkflowRunStatus.timed_out.value,
        "wr_started": WorkflowRunStatus.running.value,
        "wr_ordinary_running": WorkflowRunStatus.running.value,
    }


async def _assert_get_all_runs_v2_projects_and_filters_strict_reservation_as_queued(sqlite_db: AgentDB) -> None:
    organization = await sqlite_db.organizations.create_organization("strict runs list projection")
    workflow = await sqlite_db.workflows.create_workflow(
        title="Strict runs list projection",
        workflow_definition={"parameters": [], "blocks": []},
        organization_id=organization.organization_id,
    )
    strict_reservation = await sqlite_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=organization.organization_id,
        otp_request_id="otpr_runs_v2_projection",
    )
    await sqlite_db.tasks.create_task_run(
        task_run_type=RunType.workflow_run,
        organization_id=organization.organization_id,
        run_id=strict_reservation.workflow_run_id,
        title=workflow.title,
        status=WorkflowRunStatus.running.value,
        workflow_permanent_id=workflow.workflow_permanent_id,
    )
    await sqlite_db.tasks.create_task_run(
        task_run_type=RunType.task_v2,
        organization_id=organization.organization_id,
        run_id="tsk_v2_running_control",
        title="Running control",
        status=WorkflowRunStatus.running.value,
    )

    all_rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id=organization.organization_id)
    queued_rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id=organization.organization_id,
        status=[WorkflowRunStatus.queued.value],
    )
    running_rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id=organization.organization_id,
        status=[WorkflowRunStatus.running.value],
    )

    assert {row["run_id"]: row["status"] for row in all_rows}[strict_reservation.workflow_run_id] == "queued"
    assert strict_reservation.workflow_run_id in {row["run_id"] for row in queued_rows}
    assert strict_reservation.workflow_run_id not in {row["run_id"] for row in running_rows}
    assert "tsk_v2_running_control" in {row["run_id"] for row in running_rows}

    # A run with no task_runs row is listed only by the fallback merge, which a workflow filter turns on.
    fallback_reservation = await sqlite_db.workflow_runs.create_workflow_run(
        workflow_permanent_id=workflow.workflow_permanent_id,
        workflow_id=workflow.workflow_id,
        organization_id=organization.organization_id,
        otp_request_id="otpr_runs_v2_fallback_projection",
    )
    fallback_rows = {
        status: {
            row["run_id"]: row["status"]
            for row in await sqlite_db.workflow_runs.get_all_runs_v2(
                organization_id=organization.organization_id,
                workflow_permanent_ids=[workflow.workflow_permanent_id],
                status=[status] if status else None,
            )
        }
        for status in (None, WorkflowRunStatus.queued.value, WorkflowRunStatus.running.value)
    }
    assert fallback_rows[None][fallback_reservation.workflow_run_id] == "queued"
    assert fallback_rows[WorkflowRunStatus.queued.value][fallback_reservation.workflow_run_id] == "queued"
    assert fallback_reservation.workflow_run_id not in fallback_rows[WorkflowRunStatus.running.value]


@pytest.mark.asyncio
async def test_repair_strengthens_provisional_but_never_touches_a_finished_row(sqlite_db: AgentDB) -> None:
    proxy_category = classify_from_failure_reason("No proxy available for this run", fallback_to_unknown=True)

    # Unfinished (provisional) row from the bulk sweep: the repair strengthens the provisional
    # unattributed to the typed derived attribution and stamps finished_at.
    async with sqlite_db.Session() as session:
        provisional = _workflow_run_model(
            workflow_run_id="wr_attr_provisional",
            queued_at=_ATTR_QUEUED_AT,
            status=WorkflowRunStatus.timed_out.value,
        )
        provisional.failure_attribution = {"primary_infra_component": "unattributed"}
        provisional.finished_at = None
        session.add(provisional)
        await session.commit()

    result = await sqlite_db.workflow_runs.finish_preexisting_timed_out_workflow_run(
        "wr_attr_provisional", failure_reason="No proxy available", failure_category=proxy_category
    )
    assert result is not None
    assert (await _read_failure_attribution(sqlite_db, "wr_attr_provisional"))["primary_infra_component"] == "proxy"

    # Finished row (a genuine finalizer already stamped finished_at): the finished_at IS NULL
    # guard makes the repair a no-op, so it never overwrites a genuine finalizer's document.
    genuine = {
        "schema_version": 1,
        "classifier_version": 2,
        "failure_category": "BROWSER_ERROR",
        "primary_infra_component": "browser",
        "evidence_source": "exception_type",
        "heuristic_confidence": 0.9,
    }
    async with sqlite_db.Session() as session:
        finished = _workflow_run_model(
            workflow_run_id="wr_attr_finished",
            queued_at=_ATTR_QUEUED_AT,
            status=WorkflowRunStatus.timed_out.value,
        )
        finished.failure_attribution = genuine
        finished.finished_at = _ATTR_QUEUED_AT
        session.add(finished)
        await session.commit()

    no_op = await sqlite_db.workflow_runs.finish_preexisting_timed_out_workflow_run(
        "wr_attr_finished", failure_reason="timed out", failure_category=proxy_category
    )
    assert no_op is None
    assert (await _read_failure_attribution(sqlite_db, "wr_attr_finished"))["primary_infra_component"] == "browser"


@pytest.mark.asyncio
async def test_late_update_workflow_run_cannot_replace_existing_attribution(sqlite_db: AgentDB) -> None:
    proxy_doc = {
        "schema_version": 1,
        "classifier_version": 1,
        "failure_category": "PROXY_ERROR",
        "primary_infra_component": "proxy",
        "evidence_source": "exception_type",
        "heuristic_confidence": 0.9,
    }
    async with sqlite_db.Session() as session:
        run = _workflow_run_model(
            workflow_run_id="wr_attr_late",
            queued_at=_ATTR_QUEUED_AT,
            status=WorkflowRunStatus.failed.value,
        )
        run.failure_attribution = proxy_doc
        session.add(run)
        await session.commit()

    browser_category = classify_from_failure_reason(None, exception_name="TargetClosedError", fallback_to_unknown=True)
    await sqlite_db.workflow_runs.update_workflow_run(
        "wr_attr_late",
        status=WorkflowRunStatus.failed,
        failure_category=browser_category,
    )

    doc = await _read_failure_attribution(sqlite_db, "wr_attr_late")
    assert doc["primary_infra_component"] == "proxy"


def test_failure_attribution_absent_from_customer_facing_serializers() -> None:
    from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun as LegacyWorkflowRun
    from skyvern.schemas.runs import BaseRunResponse, BlockRunResponse, TaskRunResponse, WorkflowRunResponse

    for model in (LegacyWorkflowRun, BaseRunResponse, TaskRunResponse, WorkflowRunResponse, BlockRunResponse):
        assert "failure_attribution" not in model.model_fields, model.__name__


async def _seed_failed_run_with_attribution(sqlite_db: AgentDB, workflow_run_id: str) -> None:
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=workflow_run_id,
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.created.value,
            )
        )
        await session.commit()
    proxy_category = classify_from_failure_reason("No proxy available for this run", fallback_to_unknown=True)
    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id,
        status=WorkflowRunStatus.failed,
        failure_reason="No proxy available for this run",
        failure_category=proxy_category,
    )


@pytest.mark.asyncio
async def test_retry_reopen_clears_stale_attribution(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_reopen"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"

    async with sqlite_db.Session() as session:
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=1,
                organization_id="org_test",
                status=WorkflowRunStatus.failed.value,
                retry_decision="retry",
                next_attempt_at=_ATTR_QUEUED_AT,
            )
        )
        await session.commit()

    preparation = await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=None,
    )
    assert preparation.status == "inserted"

    async with sqlite_db.Session() as session:
        reopened = await session.get(WorkflowRunModel, workflow_run_id)
        assert reopened.status == WorkflowRunStatus.queued.value
        assert reopened.failure_attribution is None
    # SQL grain, not just ORM None: the reopen must store real SQL NULL, not JSON 'null'.
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)

    # A completed retry leaves it NULL; a differently-failed retry writes the new document.
    await sqlite_db.workflow_runs.update_workflow_run(workflow_run_id, status=WorkflowRunStatus.completed)
    assert await _read_failure_attribution(sqlite_db, workflow_run_id) is None
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_retry_reopen_then_new_failure_writes_new_document(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_reopen_refail"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    async with sqlite_db.Session() as session:
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=1,
                organization_id="org_test",
                status=WorkflowRunStatus.failed.value,
                retry_decision="retry",
                next_attempt_at=_ATTR_QUEUED_AT,
            )
        )
        await session.commit()
    await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=None,
    )

    browser_category = classify_from_failure_reason(None, exception_name="TargetClosedError", fallback_to_unknown=True)
    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id,
        status=WorkflowRunStatus.failed,
        failure_category=browser_category,
    )
    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc["primary_infra_component"] == "browser"


@pytest.mark.asyncio
async def test_fail_prepared_workflow_run_persists_unattributed_document(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_prepared"
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=workflow_run_id,
                queued_at=_ATTR_QUEUED_AT,
                status=WorkflowRunStatus.queued.value,
            )
        )
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=1,
                organization_id="org_test",
                status="queued",
            )
        )
        await session.commit()

    claimed = await sqlite_db.workflow_run_attempts.fail_prepared_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        attempt_number=1,
        failure_reason="prepared attempt never started",
    )
    assert claimed is True
    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc is not None
    assert doc["primary_infra_component"] == "unattributed"

    # Idempotent: a second call finds the row already terminal and does not change attribution.
    again = await sqlite_db.workflow_run_attempts.fail_prepared_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        attempt_number=1,
        failure_reason="prepared attempt never started",
    )
    assert again is False
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "unattributed"


@pytest.mark.asyncio
async def test_fail_prepared_does_not_clobber_existing_attribution(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_prepared_existing"
    proxy_doc = {
        "schema_version": 1,
        "classifier_version": 1,
        "failure_category": "PROXY_ERROR",
        "primary_infra_component": "proxy",
        "evidence_source": "exception_type",
        "heuristic_confidence": 0.9,
    }
    async with sqlite_db.Session() as session:
        run = _workflow_run_model(
            workflow_run_id=workflow_run_id,
            queued_at=_ATTR_QUEUED_AT,
            status=WorkflowRunStatus.queued.value,
        )
        run.failure_attribution = proxy_doc
        session.add(run)
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=1,
                organization_id="org_test",
                status="queued",
            )
        )
        await session.commit()

    await sqlite_db.workflow_run_attempts.fail_prepared_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        attempt_number=1,
        failure_reason="prepared attempt never started",
    )
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"


@pytest.mark.asyncio
async def test_bulk_timeout_persists_provisional_attribution_then_repair_strengthens(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_bulk_timeout"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"

    # Bulk stuck-run cleanup persists a bounded provisional (unattributed) attribution atomically
    # — never SQL NULL — so a stuck-run timeout is never left permanently unattributable if the
    # per-run repair does not run. failure_category is cleared so the repair can fill it.
    await sqlite_db.workflow_runs.bulk_update_workflow_runs(
        [workflow_run_id],
        status=WorkflowRunStatus.timed_out,
    )
    async with sqlite_db.Session() as session:
        marked = await session.get(WorkflowRunModel, workflow_run_id)
        assert marked.status == WorkflowRunStatus.timed_out.value
        assert marked.failure_attribution["primary_infra_component"] == "unattributed"
        assert marked.failure_category is None
        assert marked.finished_at is None
    assert not await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)

    # The repair runs only on the unfinished (provisional) row, so it safely strengthens the
    # provisional unattributed to the typed timeout attribution and fills the category.
    result = await sqlite_db.workflow_runs.finish_preexisting_timed_out_workflow_run(
        workflow_run_id,
        failure_reason="activity timeout",
        failure_category=classify_from_failure_reason("activity timeout", fallback_to_unknown=True),
    )
    assert result is not None
    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc["primary_infra_component"] == "worker"
    async with sqlite_db.Session() as session:
        repaired = await session.get(WorkflowRunModel, workflow_run_id)
        assert repaired.failure_category[0]["category"] == "INFRASTRUCTURE_ERROR"

    # Idempotent: the row is now finished, so a repeat repair is a no-op and cannot weaken it.
    repeat = await sqlite_db.workflow_runs.finish_preexisting_timed_out_workflow_run(
        workflow_run_id,
        failure_reason="activity timeout",
        failure_category=None,
    )
    assert repeat is None
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "worker"


@pytest.mark.asyncio
async def test_reset_clear_wipes_reason_category_and_attribution_when_created(sqlite_db: AgentDB) -> None:
    workflow_run_id = "wr_attr_reset"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"
    # reset_workflow_run first transitions the row to `created`, then calls this clear.
    await sqlite_db.workflow_runs.update_workflow_run(workflow_run_id, status=WorkflowRunStatus.created)

    await sqlite_db.workflow_runs.clear_workflow_run_failure_reason(workflow_run_id, "org_test")

    async with sqlite_db.Session() as session:
        cleared = await session.get(WorkflowRunModel, workflow_run_id)
        assert cleared.failure_reason is None
        # failure_category is cleared too, so a later terminal transition on the reset run does
        # not derive attribution from the stale category.
        assert cleared.failure_category is None
        assert cleared.failure_attribution is None
    # SQL grain: a reset row must be SQL NULL so it never enters a downstream projection.
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_update_to_created_clears_failure_state_and_closes_reset_window(sqlite_db: AgentDB) -> None:
    # Reopening/resetting a run to `created` clears reason/category/attribution in the same update,
    # so no stale document lingers on the non-terminal row. A later failure then derives fresh
    # attribution (COALESCE onto SQL NULL) instead of retaining the previous attempt's document.
    workflow_run_id = "wr_attr_created_clear"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"

    await sqlite_db.workflow_runs.update_workflow_run(workflow_run_id, status=WorkflowRunStatus.created)
    async with sqlite_db.Session() as session:
        reopened = await session.get(WorkflowRunModel, workflow_run_id)
        assert reopened.status == WorkflowRunStatus.created.value
        assert reopened.failure_reason is None
        assert reopened.failure_category is None
        assert reopened.failure_attribution is None
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)

    await sqlite_db.workflow_runs.update_workflow_run(
        workflow_run_id,
        status=WorkflowRunStatus.failed,
        failure_category=classify_from_failure_reason(
            None, exception_name="TargetClosedError", fallback_to_unknown=True
        ),
    )
    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc["primary_infra_component"] == "browser"


@pytest.mark.asyncio
async def test_reset_clear_is_noop_when_a_finalizer_already_took_the_row(sqlite_db: AgentDB) -> None:
    # A finalizer that raced in (created -> failed with fresh attribution) between the reset's
    # status write and this clear must not be clobbered: the clear only fires on a `created` row.
    workflow_run_id = "wr_attr_reset_raced"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    assert (await _read_failure_attribution(sqlite_db, workflow_run_id))["primary_infra_component"] == "proxy"

    # Row is still `failed` (finalizer won the race), not `created`.
    await sqlite_db.workflow_runs.clear_workflow_run_failure_reason(workflow_run_id, "org_test")

    async with sqlite_db.Session() as session:
        row = await session.get(WorkflowRunModel, workflow_run_id)
        assert row.status == WorkflowRunStatus.failed.value
        assert row.failure_attribution["primary_infra_component"] == "proxy"
        assert row.failure_category is not None


@pytest.mark.asyncio
async def test_reopen_then_cas_cancel_writes_document_after_sql_null_clear(sqlite_db: AgentDB) -> None:
    # End-to-end: fail (writes doc) -> reopen (SQL NULL) -> CAS cancel must COALESCE a new
    # document in, which is only possible because the reopen stored SQL NULL, not JSON 'null'.
    workflow_run_id = "wr_attr_reopen_cas"
    await _seed_failed_run_with_attribution(sqlite_db, workflow_run_id)
    async with sqlite_db.Session() as session:
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id=workflow_run_id,
                attempt_number=1,
                organization_id="org_test",
                status=WorkflowRunStatus.failed.value,
                retry_decision="retry",
                next_attempt_at=_ATTR_QUEUED_AT,
            )
        )
        await session.commit()

    await sqlite_db.workflow_runs.prepare_next_attempt_atomic(
        workflow_run_id=workflow_run_id,
        organization_id="org_test",
        from_attempt=1,
        expected_status=WorkflowRunStatus.failed,
        browser_session_id=None,
    )
    assert await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)

    canceled = await sqlite_db.workflow_runs.update_workflow_run_if_not_final(
        workflow_run_id=workflow_run_id,
        status=WorkflowRunStatus.canceled,
        failure_reason="canceled after reopen",
    )
    assert canceled is not None
    doc = await _read_failure_attribution(sqlite_db, workflow_run_id)
    assert doc is not None
    assert doc["primary_infra_component"] == "unattributed"
    assert not await _failure_attribution_is_sql_null(sqlite_db, workflow_run_id)


@pytest.mark.asyncio
async def test_batch_create_with_empty_list_returns_empty() -> None:
    """create_workflow_run_parameters with an empty list should short-circuit and return []."""
    session = MagicMock()
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    result = await repo.create_workflow_run_parameters(
        workflow_run_id="wr_test",
        workflow_parameter_values=[],
    )

    assert result == []
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_get_all_runs_v2_search_key_matches_run_id_and_workflow_permanent_id() -> None:
    """Regression test for SKY-8795: searching by run_id (wr_*/tsk_*) or wpid_*
    on the global runs page must match the underlying ID columns, not only
    `searchable_text` (which contains only title + url)."""
    captured_queries: list[Any] = []

    async def _execute(query):
        captured_queries.append(query)
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test", page=10, page_size=100, search_key="wr_abc123")

    assert len(captured_queries) == 2

    # Inspect WHERE clauses specifically — these columns are also in SELECT lists,
    # so substring checks on full SQL would be false positives.
    where_clause = _where_clause_sql(captured_queries[0])
    assert "task_runs.run_id" in where_clause
    # WPID search must match across both task_runs and the joined workflow_runs
    # so legacy rows with task_runs.workflow_permanent_id=NULL still hit.
    assert "coalesce(task_runs.workflow_permanent_id, workflow_runs.workflow_permanent_id)" in where_clause
    # autoescape rewrites '_' to e.g. '/_' so check the distinctive suffix.
    assert "abc123" in where_clause
    assert ".".join(("workflows", "title")) not in where_clause

    fallback_where_clause = _where_clause_sql(captured_queries[1])
    assert "workflow_runs.workflow_run_id" in fallback_where_clause
    assert ".".join(("workflows", "title")) in fallback_where_clause
    assert "workflow_runs.workflow_permanent_id" in fallback_where_clause
    assert "task_runs.run_id = workflow_runs.workflow_run_id" in fallback_where_clause

    for query in captured_queries:
        assert f"LIMIT {MAX_SEARCH_FETCH_LIMIT}" in _query_sql(query)


@pytest.mark.asyncio
async def test_get_all_runs_v2_search_key_matches_parameter_inputs() -> None:
    """Regression test for SKY-11217: Run History search must match agent input values
    (workflow_run_parameters key/description/value + extra_http_headers) on the primary
    task_runs query — not only searchable_text/run_id/wpid. The SKY-7600 unified task_runs
    migration repointed the runs list to the v2 path and dropped parameter-value search for
    runs that have a task_runs row (the common case); the fallback query only covers orphan
    workflow_runs, so param search must live on the primary query too."""
    captured_queries: list[Any] = []

    async def _execute(query):
        captured_queries.append(query)
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    token = RUN_INPUT_SEARCH_ACCESS.set(RunInputSearchAccess(run_inputs=True, agent_definition=True))
    try:
        await repo.get_all_runs_v2(organization_id="o_test", search_key="Paris")
    finally:
        RUN_INPUT_SEARCH_ACCESS.reset(token)

    primary_where = _where_clause_sql(captured_queries[0])
    # Parameter EXISTS subqueries correlate on the run_id of the primary task_runs row.
    assert "workflow_run_parameters.workflow_run_id = task_runs.run_id" in primary_where
    assert "workflow_run_parameters.value" in primary_where
    assert "workflow_parameters.key" in primary_where
    assert "workflow_parameters.description" in primary_where
    assert "extra_http_headers" in primary_where
    # Param search must not drag workflows.title into the primary query (no implicit FROM workflows).
    assert ".".join(("workflows", "title")) not in primary_where


# SKY-15975: every run-level identifier a power user has in hand must find its run. Each term is
# unique to exactly one seeded run, so an over-broad clause fails the same assertion an absent one does;
# the pool and fallback workflows each carry a sibling run whose recorded selection replaced the
# definition's credential, so matching the definition alone returns two runs and fails. wr_mentions_ids
# only mentions a profile, session, run and task id in its webhook URL, so a substring arm on those ids fails too.
_COMPLETE_RUN_ID = "wr_100000000000000001"
_COMPLETE_TASK_ID = "tsk_100000000000000002"
_STANDALONE_TASK_ID = "tsk_100000000000000003"
_RUN_IDENTIFIER_SEARCH_CASES = (
    ("hooks.example.com/notify", "wr_webhook"),
    ("bp_1001", "wr_profile"),
    ("pbs_1002", "wr_session"),
    ("cred_1003", "wr_sequential_credential"),
    ("cred_1004", "wr_selected_credential"),
    ("cred_1005", "wr_bound_credential"),
    ("cred_1006", "wr_pool_primary"),
    ("cred_1007", "wr_pool_member"),
    ("cred_1008", "wr_fallback_primary"),
    ("cred_1009", "wr_fallback_retry"),
    ("cred_1010", "wr_selected_credential"),
    ("pbs_1011", "wr_previous_session"),
    ("pbs_1012", "wr_previous_session"),
    ("bp_1015", "wr_previous_profile"),
    ("cred_1016", "wr_two_parameters"),
    ("cred_1017", "wr_two_parameters"),
    (_COMPLETE_RUN_ID, _COMPLETE_RUN_ID),
    (_COMPLETE_TASK_ID, "wr_with_task"),
)


def _credential_selection(workflow_run_id: str, credential_id: str) -> WorkflowRunCredentialSelectionModel:
    return WorkflowRunCredentialSelectionModel(
        organization_id="org_test",
        workflow_run_id=workflow_run_id,
        workflow_permanent_id="wpid_test",
        parameter_key="login",
        credential_id=credential_id,
    )


async def _seed_run_identifier_runs(sqlite_db: AgentDB, *, with_task_runs: bool) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    workflow_ids = ("wf_test", "wf_single", "wf_pool", "wf_fallback", "wf_two_parameters")
    bound_at = created_at - timedelta(days=1)
    runs = [
        _workflow_run_model(
            workflow_run_id="wr_webhook",
            queued_at=created_at,
            webhook_callback_url="https://hooks.example.com/notify",
        ),
        _workflow_run_model(
            workflow_run_id="wr_mentions_ids",
            queued_at=created_at,
            webhook_callback_url=f"https://hooks.example.com/bp_1001/pbs_1002/{_COMPLETE_RUN_ID}/{_COMPLETE_TASK_ID}",
        ),
        _workflow_run_model(workflow_run_id="wr_profile", queued_at=created_at, browser_profile_id="bp_1001"),
        _workflow_run_model(workflow_run_id="wr_session", queued_at=created_at, browser_session_id="pbs_1002"),
        _workflow_run_model(
            workflow_run_id="wr_sequential_credential",
            queued_at=created_at,
            sequential_credential_id="cred_1003",
        ),
        _workflow_run_model(workflow_run_id="wr_selected_credential", queued_at=created_at),
        _workflow_run_model(workflow_run_id="wr_previous_session", queued_at=created_at, browser_session_id="pbs_1013"),
        _workflow_run_model(workflow_run_id="wr_previous_profile", queued_at=created_at, browser_profile_id="bp_1014"),
        _workflow_run_model(workflow_run_id="wr_bound_credential", queued_at=created_at, workflow_id="wf_single"),
        _workflow_run_model(workflow_run_id="wr_pool_primary", queued_at=created_at, workflow_id="wf_pool"),
        _workflow_run_model(workflow_run_id="wr_pool_member", queued_at=created_at, workflow_id="wf_pool"),
        _workflow_run_model(workflow_run_id="wr_fallback_primary", queued_at=created_at, workflow_id="wf_fallback"),
        _workflow_run_model(workflow_run_id="wr_fallback_retry", queued_at=created_at, workflow_id="wf_fallback"),
        _workflow_run_model(workflow_run_id="wr_two_parameters", queued_at=created_at, workflow_id="wf_two_parameters"),
        _workflow_run_model(workflow_run_id=_COMPLETE_RUN_ID, queued_at=created_at),
        _workflow_run_model(workflow_run_id="wr_with_task", queued_at=created_at),
    ]

    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(
            [
                WorkflowModel(
                    workflow_id=workflow_id,
                    workflow_permanent_id="wpid_test",
                    title="identifier fixture",
                    workflow_definition={},
                    version=version,
                )
                for version, workflow_id in enumerate(workflow_ids, start=1)
            ]
        )
        session.add_all(runs)
        await session.flush()
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id="wr_previous_profile",
                attempt_number=1,
                organization_id="org_test",
                status="failed",
                browser_profile_id="bp_1015",
            )
        )
        if with_task_runs:
            session.add_all(
                [
                    _task_run_model(
                        run_id=run.workflow_run_id,
                        created_at=created_at,
                        workflow_permanent_id="wpid_test",
                    )
                    for run in runs
                ]
            )
        session.add_all(
            [
                _credential_selection("wr_selected_credential", "cred_1004"),
                _credential_selection("wr_selected_credential:attempt:1", "cred_1010"),
                _credential_selection("wr_pool_primary", "cred_1006"),
                _credential_selection("wr_pool_member", "cred_1007"),
                _credential_selection("wr_fallback_retry", "cred_1009"),
                _credential_selection("wr_two_parameters", "cred_1017"),
            ]
        )
        session.add_all(
            [
                TaskModel(
                    task_id="tsk_previous_session",
                    organization_id="org_test",
                    workflow_run_id="wr_previous_session",
                    status="completed",
                    browser_session_id="pbs_1011",
                ),
                TaskV2Model(
                    observer_cruise_id="tsk_v2_previous_session",
                    organization_id="org_test",
                    workflow_run_id="wr_previous_session",
                    browser_session_id="pbs_1012",
                ),
                TaskModel(
                    task_id=_COMPLETE_TASK_ID,
                    organization_id="org_test",
                    workflow_run_id="wr_with_task",
                    status="completed",
                ),
            ]
        )
        session.add_all(
            [
                CredentialParameterModel(
                    workflow_id="wf_single", key="login", credential_id="cred_1005", created_at=bound_at
                ),
                CredentialParameterModel(
                    workflow_id="wf_pool",
                    key="login",
                    credential_id="cred_1006",
                    credential_ids=["cred_1006", "cred_1007"],
                    created_at=bound_at,
                ),
                CredentialParameterModel(
                    workflow_id="wf_fallback",
                    key="login",
                    credential_id="cred_1008",
                    fallback_credential_ids=["cred_1009"],
                    created_at=bound_at,
                ),
                # The selection above overrides only "login"; "backup_login" still binds the same credential.
                CredentialParameterModel(
                    workflow_id="wf_two_parameters", key="login", credential_id="cred_1016", created_at=bound_at
                ),
                CredentialParameterModel(
                    workflow_id="wf_two_parameters", key="backup_login", credential_id="cred_1016", created_at=bound_at
                ),
            ]
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_get_all_runs_v2_search_key_matches_run_identifiers(sqlite_db: AgentDB) -> None:
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=True)

    async with sqlite_db.Session() as session:
        task_run = (await session.scalars(select(TaskRunModel).where(TaskRunModel.run_id == "wr_webhook"))).one()
        task_run.searchable_text = "projection-only-text-match"
        await session.commit()

    for search_key, expected_run_id in (*_RUN_IDENTIFIER_SEARCH_CASES, ("projection-only-text-match", "wr_webhook")):
        rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_test", search_key=search_key)
        assert {row["run_id"] for row in rows} == {expected_run_id}, search_key
        assert all("searchable_text" not in row for row in rows), search_key


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_get_workflow_runs_for_workflow_permanent_id_search_key_matches_run_identifiers(
    sqlite_db: AgentDB,
) -> None:
    # Covers the shared WorkflowRunModel filter behind the per-workflow runs table, /workflows/runs,
    # and the orphan fallback leg of the global runs list.
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)

    for search_key, expected_run_id in _RUN_IDENTIFIER_SEARCH_CASES:
        runs = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
            workflow_permanent_id="wpid_test",
            organization_id="org_test",
            search_key=search_key,
        )
        assert {run.workflow_run_id for run in runs} == {expected_run_id}, search_key


@pytest.mark.asyncio
async def test_run_input_search_arms_match_only_what_the_list_route_grants(sqlite_db: AgentDB) -> None:
    run = _workflow_run_model(workflow_run_id="wr_inputs", queued_at=datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc))
    run.extra_http_headers = {"X-Api-Token": "hdr-value-981"}
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add(
            WorkflowModel(
                workflow_id="wf_test",
                workflow_permanent_id="wpid_test",
                title="inputs",
                workflow_definition={},
                version=1,
            )
        )
        session.add(
            WorkflowParameterModel(
                workflow_parameter_id="wp_member",
                workflow_parameter_type="string",
                key="member_number",
                workflow_id="wf_test",
            )
        )
        session.add(run)
        await session.flush()
        session.add(
            WorkflowRunParameterModel(workflow_run_id="wr_inputs", workflow_parameter_id="wp_member", value="pv-4417")
        )
        await session.commit()

    async def matches(search_key: str) -> tuple[set[str], set[str]]:
        per_agent = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
            workflow_permanent_id="wpid_test", organization_id="org_test", search_key=search_key
        )
        org_wide = await sqlite_db.workflow_runs.get_all_runs(organization_id="org_test", search_key=search_key)
        return {r.workflow_run_id for r in per_agent}, {r.workflow_run_id for r in org_wide}

    async def matches_with(access: RunInputSearchAccess, search_key: str) -> tuple[set[str], set[str]]:
        token = RUN_INPUT_SEARCH_ACCESS.set(access)
        try:
            return await matches(search_key)
        finally:
            RUN_INPUT_SEARCH_ACCESS.reset(token)

    found = ({"wr_inputs"}, {"wr_inputs"})
    # Without a grant from a list route, no input arm matches.
    for search_key in ("pv-44", "hdr-value", "member_num"):
        assert await matches(search_key) == (set(), set()), search_key
    inputs_only = RunInputSearchAccess(run_inputs=True)
    definition_only = RunInputSearchAccess(agent_definition=True)
    assert await matches_with(inputs_only, "pv-44") == found
    # Responses show a literal header value as ***, so search matches the header name and never the value.
    assert await matches_with(inputs_only, "hdr-value") == (set(), set())
    assert await matches_with(inputs_only, "api-tok") == found
    assert await matches_with(inputs_only, "member_num") == (set(), set())
    assert await matches_with(definition_only, "member_num") == found
    assert await matches_with(definition_only, "pv-44") == (set(), set())


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_definition", [True, False], ids=["agent-reader", "no-agent-read"])
async def test_run_identifier_search_without_run_read_matches_only_visible_identifiers(
    sqlite_db: AgentDB, agent_definition: bool
) -> None:
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)
    cases = {
        "hooks.example.com/notify": set(),
        "cred_1003": set(),
        "cred_1004": set(),
        "cred_1005": {"wr_bound_credential"} if agent_definition else set(),
        "bp_1001": {"wr_profile"},
        "pbs_1002": {"wr_session"},
    }
    token = RUN_INPUT_SEARCH_ACCESS.set(RunInputSearchAccess(run_inputs=False, agent_definition=agent_definition))
    try:
        for search_key, expected in cases.items():
            runs = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
                workflow_permanent_id="wpid_test", organization_id="org_test", search_key=search_key
            )
            assert {run.workflow_run_id for run in runs} == expected, search_key
    finally:
        RUN_INPUT_SEARCH_ACCESS.reset(token)


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_partial_run_id_search_keeps_substring_matching(sqlite_db: AgentDB) -> None:
    # Only a complete run id is matched by equality; one still being typed must keep finding every run
    # that mentions it.
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)

    runs = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="org_test",
        search_key=_COMPLETE_RUN_ID[:-4],
    )

    assert {run.workflow_run_id for run in runs} == {_COMPLETE_RUN_ID, "wr_mentions_ids"}


@pytest.mark.asyncio
async def test_complete_standalone_task_id_search_finds_the_task_within_its_org(sqlite_db: AgentDB) -> None:
    # A standalone task has no workflow run, so both runs lists must find it through its own task row. The
    # task lookup carries no org filter of its own, so another org searching the same ids must get nothing.
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    mentions_url = f"https://example.com/{_STANDALONE_TASK_ID}"
    decoy_task_run = _task_run_model(
        run_id="tsk_mentions_standalone", created_at=created_at, workflow_permanent_id=None, task_run_type="task_v1"
    )
    decoy_task_run.searchable_text = mentions_url
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _task_run_model(
                    run_id=_STANDALONE_TASK_ID,
                    created_at=created_at,
                    workflow_permanent_id=None,
                    task_run_type="task_v1",
                ),
                decoy_task_run,
                TaskModel(
                    task_id=_STANDALONE_TASK_ID,
                    organization_id="org_test",
                    status="completed",
                    url="https://example.com/standalone",
                    created_at=datetime(2026, 7, 20, 12, 0),
                ),
                TaskModel(
                    task_id="tsk_mentions_standalone",
                    organization_id="org_test",
                    status="completed",
                    url=mentions_url,
                    created_at=datetime(2026, 7, 20, 12, 0),
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_test", search_key=_STANDALONE_TASK_ID)
    legacy_runs = await sqlite_db.workflow_runs.get_all_runs(organization_id="org_test", search_key=_STANDALONE_TASK_ID)

    assert {row["run_id"] for row in rows} == {_STANDALONE_TASK_ID}
    assert [getattr(run, "task_id", None) for run in legacy_runs] == [_STANDALONE_TASK_ID]
    for search_key in (_COMPLETE_RUN_ID, _COMPLETE_TASK_ID, _STANDALONE_TASK_ID):
        assert await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_other", search_key=search_key) == []
        assert await sqlite_db.workflow_runs.get_all_runs(organization_id="org_other", search_key=search_key) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_credential_search_follows_an_in_place_definition_edit(sqlite_db: AgentDB) -> None:
    # An in-place edit rebinds a workflow version without creating a new one, so each run has to match
    # the credential its version was bound to when that run was created.
    bound_at = datetime(2026, 7, 20, 12, 0)
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(
            [
                WorkflowModel(
                    workflow_id="wf_edited",
                    organization_id="org_test",
                    workflow_permanent_id="wpid_test",
                    title="edited in place",
                    workflow_definition={},
                    version=1,
                ),
                CredentialParameterModel(
                    credential_parameter_id="cp_login",
                    workflow_id="wf_edited",
                    key="login",
                    credential_id="cred_2001",
                    created_at=bound_at,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_before_edit", queued_at=bound_at + timedelta(hours=1), workflow_id="wf_edited"
                ),
            ]
        )
        await session.commit()

    await sqlite_db.workflows.update_workflow_and_reconcile_definition_params(
        workflow_id="wf_edited",
        workflow_definition=WorkflowDefinition(
            parameters=[
                CredentialParameter(
                    credential_parameter_id="cp_login",
                    workflow_id="wf_edited",
                    key="login",
                    credential_id="cred_2002",
                    created_at=bound_at,
                    modified_at=bound_at,
                )
            ],
            blocks=[],
        ),
    )
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_after_edit", queued_at=naive_utc_now() + timedelta(hours=1), workflow_id="wf_edited"
            )
        )
        await session.commit()

    for search_key, expected_run_id in (("cred_2001", "wr_before_edit"), ("cred_2002", "wr_after_edit")):
        runs = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
            workflow_permanent_id="wpid_test",
            organization_id="org_test",
            search_key=search_key,
        )
        assert {run.workflow_run_id for run in runs} == {expected_run_id}, search_key


@pytest.mark.parametrize(
    ("search_key", "expected_run_id"),
    [("cred_1003", "wr_sequential_credential"), ("bp_1001", "wr_profile"), ("pbs_1002", "wr_session")],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_get_all_runs_legacy_search_excludes_unmatched_standalone_tasks(
    sqlite_db: AgentDB, search_key: str, expected_run_id: str
) -> None:
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)
    async with sqlite_db.Session() as session:
        session.add(
            TaskModel(
                task_id="tsk_noise",
                organization_id="org_test",
                status="completed",
                title="Unrelated task",
                url="https://example.com/other",
                created_at=datetime(2026, 7, 21, 12, 0),
            )
        )
        await session.commit()

    runs = await sqlite_db.workflow_runs.get_all_runs(organization_id="org_test", search_key=search_key, page_size=1)

    assert [getattr(run, "workflow_run_id", None) for run in runs] == [expected_run_id]


@pytest.mark.asyncio
async def test_get_all_runs_legacy_search_matches_standalone_browser_session(sqlite_db: AgentDB) -> None:
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                TaskModel(
                    task_id="tsk_session",
                    organization_id="org_test",
                    status="completed",
                    browser_session_id="pbs_3001",
                    url="https://example.com/session",
                    created_at=datetime(2026, 7, 20, 12, 0),
                ),
                TaskModel(
                    task_id="tsk_noise",
                    organization_id="org_test",
                    status="completed",
                    browser_session_id="pbs_3002",
                    url="https://example.com/other",
                    created_at=datetime(2026, 7, 21, 12, 0),
                ),
            ]
        )
        await session.commit()

    runs = await sqlite_db.workflow_runs.get_all_runs(organization_id="org_test", search_key="pbs_3001", page_size=1)

    assert [getattr(run, "task_id", None) for run in runs] == ["tsk_session"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_get_all_runs_legacy_webhook_search_excludes_unmatched_standalone_tasks(sqlite_db: AgentDB) -> None:
    await _seed_run_identifier_runs(sqlite_db, with_task_runs=False)
    async with sqlite_db.Session() as session:
        session.add(
            TaskModel(
                task_id="tsk_noise",
                organization_id="org_test",
                status="completed",
                title="Unrelated task",
                url="https://example.com/other",
                created_at=datetime(2026, 7, 21, 12, 0),
            )
        )
        await session.commit()

    runs = await sqlite_db.workflow_runs.get_all_runs(
        organization_id="org_test", search_key="hooks.example.com/notify", page_size=1
    )

    assert [getattr(run, "workflow_run_id", None) for run in runs] == ["wr_webhook"]


@pytest.mark.asyncio
async def test_get_all_runs_legacy_free_text_matches_standalone_task_title(sqlite_db: AgentDB) -> None:
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(
            [
                TaskModel(
                    task_id="tsk_match",
                    organization_id="org_test",
                    status="completed",
                    title="Invoice check",
                    url="https://example.com/invoice",
                    created_at=datetime(2026, 7, 20, 12, 0),
                ),
                TaskModel(
                    task_id="tsk_noise",
                    organization_id="org_test",
                    status="completed",
                    title="Unrelated task",
                    url="https://example.com/other",
                    created_at=datetime(2026, 7, 21, 12, 0),
                ),
            ]
        )
        await session.commit()

    runs = await sqlite_db.workflow_runs.get_all_runs(organization_id="org_test", search_key="Invoice", page_size=1)

    assert [getattr(run, "task_id", None) for run in runs] == ["tsk_match"]


@pytest.mark.asyncio
async def test_get_all_runs_v2_search_key_matches_standalone_task_browser_session(sqlite_db: AgentDB) -> None:
    # task_v1/task_v2 rows join workflow_runs as NULL, so their session id has to come from the task row.
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(
            [
                _task_run_model(
                    run_id="tsk_1", created_at=created_at, workflow_permanent_id=None, task_run_type="task_v1"
                ),
                _task_run_model(
                    run_id="tsk_v2_1", created_at=created_at, workflow_permanent_id=None, task_run_type="task_v2"
                ),
                _task_run_model(
                    run_id="tsk_2", created_at=created_at, workflow_permanent_id=None, task_run_type="task_v1"
                ),
                TaskModel(
                    task_id="tsk_1", organization_id="org_test", status="completed", browser_session_id="pbs_3001"
                ),
                TaskModel(
                    task_id="tsk_2", organization_id="org_test", status="completed", browser_session_id="pbs_3003"
                ),
                TaskV2Model(observer_cruise_id="tsk_v2_1", organization_id="org_test", browser_session_id="pbs_3002"),
            ]
        )
        await session.commit()

    for search_key, expected in (("pbs_3001", "tsk_1"), ("pbs_3002", "tsk_v2_1")):
        rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_test", search_key=search_key)
        assert {row["run_id"] for row in rows} == {expected}


@pytest.mark.asyncio
async def test_get_all_runs_v2_selects_workflow_deleted_flag() -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test")

    rendered = str(captured["query"].compile(compile_kwargs={"literal_binds": True}))
    assert "AS workflow_deleted" in rendered
    # NOT EXISTS subquery against an active (non-deleted) workflows row.
    assert "NOT (EXISTS" in rendered
    assert "workflows.deleted_at IS NULL" in rendered
    # WPID must coalesce task_runs over workflow_runs so legacy rows where
    # task_runs.workflow_permanent_id is NULL still resolve via the join.
    assert "coalesce(task_runs.workflow_permanent_id, workflow_runs.workflow_permanent_id)" in rendered


@pytest.mark.asyncio
async def test_get_all_runs_v2_status_filter_uses_coalesced_effective_status() -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test")

    where_clause = _where_clause_sql(captured["query"]).lower()
    assert "coalesce(case when" in where_clause
    assert "workflow_runs.otp_request_id is not null" in where_clause
    assert "workflow_runs.started_at is null" in where_clause
    assert "then 'queued' else workflow_runs.status end, task_runs.status) is not null" in where_clause
    assert "task_runs.status is not null" not in where_clause


@pytest.mark.asyncio
async def test_get_all_runs_v2_run_type_filter_applies_task_run_type_predicate() -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test", run_type=["task_v1", "task_v2"])

    where_clause = _where_clause_sql(captured["query"])
    assert "task_runs.task_run_type IN ('task_v1', 'task_v2')" in where_clause


@pytest.mark.asyncio
async def test_get_all_runs_v2_run_type_filter_gates_workflow_run_search_fallback() -> None:
    """The search fallback query only ever yields workflow_run rows, so it must be
    skipped when the run_type filter excludes workflow_run and kept when it doesn't."""
    captured_queries: list[Any] = []

    async def _execute(query):
        captured_queries.append(query)
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test", search_key="wr_abc123", run_type=["task_v1"])
    assert len(captured_queries) == 1

    captured_queries.clear()
    await repo.get_all_runs_v2(organization_id="o_test", search_key="wr_abc123", run_type=["task_v1", "workflow_run"])
    assert len(captured_queries) == 2


@pytest.mark.asyncio
async def test_get_all_runs_v2_filters_by_one_workflow_and_excludes_null_wpid_tasks(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_agent_a",
                    workflow_permanent_id="wpid_a",
                    queued_at=created_at,
                    status=WorkflowRunStatus.completed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_agent_b",
                    workflow_permanent_id="wpid_b",
                    queued_at=created_at,
                    status=WorkflowRunStatus.completed.value,
                ),
                _task_run_model(
                    run_id="wr_agent_a",
                    created_at=created_at,
                    workflow_permanent_id="wpid_a",
                ),
                _task_run_model(
                    run_id="wr_agent_b",
                    created_at=created_at,
                    workflow_permanent_id="wpid_b",
                ),
                _task_run_model(
                    run_id="tsk_standalone",
                    created_at=created_at,
                    workflow_permanent_id=None,
                    task_run_type=RunType.task_v1.value,
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        workflow_permanent_ids=["wpid_a"],
    )

    assert {row["run_id"] for row in rows} == {"wr_agent_a"}


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_uses_or_semantics(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _task_run_model(run_id="wr_agent_a", created_at=created_at, workflow_permanent_id="wpid_a"),
                _task_run_model(run_id="wr_agent_b", created_at=created_at, workflow_permanent_id="wpid_b"),
                _task_run_model(run_id="wr_agent_c", created_at=created_at, workflow_permanent_id="wpid_c"),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        workflow_permanent_ids=["wpid_a", "wpid_b"],
    )

    assert {row["run_id"] for row in rows} == {"wr_agent_a", "wr_agent_b"}


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_composes_with_status(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_agent_a_completed",
                    workflow_permanent_id="wpid_a",
                    queued_at=created_at,
                    status=WorkflowRunStatus.completed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_agent_a_failed",
                    workflow_permanent_id="wpid_a",
                    queued_at=created_at,
                    status=WorkflowRunStatus.failed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_agent_b_completed",
                    workflow_permanent_id="wpid_b",
                    queued_at=created_at,
                    status=WorkflowRunStatus.completed.value,
                ),
                _task_run_model(
                    run_id="wr_agent_a_completed",
                    created_at=created_at,
                    workflow_permanent_id="wpid_a",
                ),
                _task_run_model(
                    run_id="wr_agent_a_failed",
                    created_at=created_at,
                    workflow_permanent_id="wpid_a",
                    status=WorkflowRunStatus.failed.value,
                ),
                _task_run_model(
                    run_id="wr_agent_b_completed",
                    created_at=created_at,
                    workflow_permanent_id="wpid_b",
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        status=[WorkflowRunStatus.completed.value],
        workflow_permanent_ids=["wpid_a"],
    )

    assert {row["run_id"] for row in rows} == {"wr_agent_a_completed"}


@pytest.mark.asyncio
async def test_get_all_runs_v2_failure_category_filter_matches_top_category_and_excludes_canceled(
    sqlite_db: AgentDB,
) -> None:
    """SKY-14821: filtering by failure_category matches only the classifier's top category, and
    never returns a canceled run even if it happens to carry a matching category."""
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    matching_category = [{"category": "ANTI_BOT_DETECTION", "confidence_float": 0.9, "reasoning": "blocked"}]
    other_category = [{"category": "AUTH_FAILURE", "confidence_float": 0.9, "reasoning": "bad login"}]

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_matches",
                    queued_at=created_at,
                    status=WorkflowRunStatus.failed.value,
                    failure_category=matching_category,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_other_category",
                    queued_at=created_at,
                    status=WorkflowRunStatus.failed.value,
                    failure_category=other_category,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_canceled_but_matches",
                    queued_at=created_at,
                    status=WorkflowRunStatus.canceled.value,
                    failure_category=matching_category,
                ),
                _task_run_model(
                    run_id="wr_matches",
                    created_at=created_at,
                    workflow_permanent_id="wpid_test",
                    status=WorkflowRunStatus.failed.value,
                ),
                _task_run_model(
                    run_id="wr_other_category",
                    created_at=created_at,
                    workflow_permanent_id="wpid_test",
                    status=WorkflowRunStatus.failed.value,
                ),
                _task_run_model(
                    run_id="wr_canceled_but_matches",
                    created_at=created_at,
                    workflow_permanent_id="wpid_test",
                    status=WorkflowRunStatus.canceled.value,
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        failure_category="ANTI_BOT_DETECTION",
    )

    assert {row["run_id"] for row in rows} == {"wr_matches"}


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_applies_to_search_fallback(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_orphan_target",
                workflow_permanent_id="wpid_target",
                queued_at=created_at,
                status=WorkflowRunStatus.completed.value,
            )
        )
        await session.commit()

    excluded_rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        search_key="orphan_target",
        workflow_permanent_ids=["wpid_other"],
    )
    included_rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        search_key="orphan_target",
        workflow_permanent_ids=["wpid_target"],
    )

    assert "wr_orphan_target" not in {row["run_id"] for row in excluded_rows}
    assert "wr_orphan_target" in {row["run_id"] for row in included_rows}
    assert all("searchable_text" not in row for row in included_rows)


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_merges_orphan_runs_by_created_at(sqlite_db: AgentDB) -> None:
    newest = datetime(2026, 7, 20, 12, 3, tzinfo=timezone.utc)
    middle = datetime(2026, 7, 20, 12, 2, tzinfo=timezone.utc)
    oldest = datetime(2026, 7, 20, 12, 1, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_backed_newest",
                    workflow_permanent_id="wpid_target",
                    queued_at=newest,
                    status=WorkflowRunStatus.completed.value,
                ),
                _task_run_model(
                    run_id="wr_backed_newest",
                    created_at=newest,
                    workflow_permanent_id="wpid_target",
                ),
                _workflow_run_model(
                    workflow_run_id="wr_orphan_middle",
                    workflow_permanent_id="wpid_target",
                    queued_at=middle,
                    status=WorkflowRunStatus.completed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_backed_oldest",
                    workflow_permanent_id="wpid_target",
                    queued_at=oldest,
                    status=WorkflowRunStatus.completed.value,
                ),
                _task_run_model(
                    run_id="wr_backed_oldest",
                    created_at=oldest,
                    workflow_permanent_id="wpid_target",
                ),
                _workflow_run_model(
                    workflow_run_id="wr_orphan_oldest",
                    workflow_permanent_id="wpid_target",
                    queued_at=oldest,
                    status=WorkflowRunStatus.completed.value,
                ),
            ]
        )
        await session.commit()

    expected_pages = [
        ["wr_backed_newest", "wr_orphan_middle", "wr_backed_oldest"],
        ["wr_orphan_oldest"],
        [],
    ]
    for page, expected_run_ids in enumerate(expected_pages, start=1):
        rows = await sqlite_db.workflow_runs.get_all_runs_v2(
            organization_id="org_test",
            workflow_permanent_ids=["wpid_target"],
            page=page,
            page_size=3,
        )
        assert [row["run_id"] for row in rows] == expected_run_ids
        assert all(type(row) is dict for row in rows)


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_skips_orphan_fallback_for_task_run_type(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_orphan_target",
                workflow_permanent_id="wpid_target",
                queued_at=created_at,
                status=WorkflowRunStatus.completed.value,
            )
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        workflow_permanent_ids=["wpid_target"],
        run_type=[RunType.task_v1.value],
    )

    assert rows == []


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_does_not_search_filter_orphan_fallback(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_unrelated_orphan",
                workflow_permanent_id="wpid_target",
                queued_at=created_at,
                status=WorkflowRunStatus.completed.value,
            )
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        workflow_permanent_ids=["wpid_target"],
    )

    assert [row["run_id"] for row in rows] == ["wr_unrelated_orphan"]
    assert rows[0]["title"] is None


@pytest.mark.asyncio
async def test_get_all_runs_v2_workflow_filter_uses_joined_wpid_for_legacy_task_rows(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_legacy",
                    workflow_permanent_id="wpid_legacy",
                    queued_at=created_at,
                    status=WorkflowRunStatus.completed.value,
                ),
                _task_run_model(
                    run_id="wr_legacy",
                    created_at=created_at,
                    workflow_permanent_id=None,
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(
        organization_id="org_test",
        workflow_permanent_ids=["wpid_legacy"],
    )

    assert {row["run_id"] for row in rows} == {"wr_legacy"}
    assert rows[0]["workflow_permanent_id"] == "wpid_legacy"


@pytest.mark.asyncio
async def test_get_all_runs_v2_lists_ember_session_workflow_runs_unless_excluded(sqlite_db: AgentDB) -> None:
    created_at = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    ember_runs = [
        _workflow_run_model(workflow_run_id=run_id, queued_at=created_at, status=WorkflowRunStatus.completed.value)
        for run_id in ("wr_ember", "wr_ember_unattributed", "wr_ember_no_task_run")
    ]
    for run in ember_runs:
        run.ember_session_id = "wcc_test"
    # Ember runs created before created_by was recorded have only the session id.
    ember_runs[0].created_by = EMBER_RUN_CREATOR
    ember_runs[0].requested_by = "user_requester"
    ember_runs[1].requested_by = "scoped_api_key:oat_test:user_requester"
    ember_runs[2].requested_by = "org_test_user"
    member_runs = [
        _workflow_run_model(workflow_run_id=run_id, queued_at=created_at, status=WorkflowRunStatus.completed.value)
        for run_id in ("wr_member", "wr_member_no_task_run")
    ]
    for run in member_runs:
        run.created_by = "user_member"
        run.requested_by = "member_api_key:oat_test"

    async with sqlite_db.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="wf_test", workflow_permanent_id="wpid_test", title="test", workflow_definition={}
            )
        )
        session.add_all([*ember_runs, *member_runs])
        session.add_all(
            [
                _task_run_model(run_id=run_id, created_at=created_at, workflow_permanent_id=None)
                for run_id in ("wr_ember", "wr_ember_unattributed", "wr_member")
            ]
        )
        await session.commit()

    async def listed(**kwargs: Any) -> set[tuple[str, str | None, str | None]]:
        rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_test", **kwargs)
        return {(row["run_id"], row["created_by"], row["requested_by"]) for row in rows}

    assert await listed() == {
        ("wr_ember", EMBER_RUN_CREATOR, "user_requester"),
        ("wr_ember_unattributed", EMBER_RUN_CREATOR, None),
        ("wr_member", "user_member", None),
    }
    # An agent filter also merges in runs with no task_runs row.
    assert await listed(workflow_permanent_ids=["wpid_test"]) == {
        ("wr_ember", EMBER_RUN_CREATOR, "user_requester"),
        ("wr_ember_unattributed", EMBER_RUN_CREATOR, None),
        ("wr_ember_no_task_run", EMBER_RUN_CREATOR, None),
        ("wr_member", "user_member", None),
        ("wr_member_no_task_run", "user_member", None),
    }
    assert await listed(exclude_ember_runs=True) == {("wr_member", "user_member", None)}
    assert await listed(exclude_ember_runs=True, workflow_permanent_ids=["wpid_test"]) == {
        ("wr_member", "user_member", None),
        ("wr_member_no_task_run", "user_member", None),
    }

    agent_runs_tab = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test", organization_id="org_test", include_ember_runs=True
    )
    agent_runs_api = await sqlite_db.workflow_runs.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test", organization_id="org_test"
    )

    assert {run.workflow_run_id for run in agent_runs_tab} == {
        "wr_ember",
        "wr_ember_unattributed",
        "wr_ember_no_task_run",
        "wr_member",
        "wr_member_no_task_run",
    }
    assert {run.workflow_run_id for run in agent_runs_api} == {"wr_member", "wr_member_no_task_run"}


@pytest.mark.asyncio
async def test_get_all_runs_excludes_ember_session_workflow_runs() -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)
    session.scalars = AsyncMock(return_value=_EmptyExecuteResult())

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs(organization_id="o_test")

    where_clause = _where_clause_sql(captured["query"])
    assert "workflow_runs.copilot_session_id IS NULL" in where_clause
    _assert_not_filtering_ember_authored_workflows(where_clause)


@pytest.mark.asyncio
async def test_workflow_run_history_queries_exclude_ember_session_runs() -> None:
    captured_queries: list[Any] = []

    async def _execute(query):
        captured_queries.append(query)
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_workflow_runs(organization_id="o_test")
    await repo.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        exclude_child_runs=True,
    )

    assert len(captured_queries) == 2
    for query in captured_queries:
        where_clause = _where_clause_sql(query)
        assert "workflow_runs.copilot_session_id IS NULL" in where_clause
        _assert_not_filtering_ember_authored_workflows(where_clause)
    workflow_runs_for_workflow_clause = _where_clause_sql(captured_queries[1])
    assert "workflow_runs.parent_workflow_run_id IS NULL" in workflow_runs_for_workflow_clause


@pytest.mark.asyncio
async def test_get_workflow_runs_for_workflow_permanent_id_keeps_child_runs_by_default() -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
    )

    where_clause = _where_clause_sql(captured["query"])
    assert "workflow_runs.parent_workflow_run_id IS NULL" not in where_clause
    assert "workflow_runs.copilot_session_id IS NULL" in where_clause


@pytest.mark.asyncio
async def test_get_workflow_runs_for_browser_session_filters_and_excludes(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    async def _execute(query):
        captured["query"] = query
        return _EmptyExecuteResult()

    session = MagicMock()
    session.execute = AsyncMock(side_effect=_execute)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_workflow_runs_for_browser_session(
        browser_session_id="pbs_abc123",
        organization_id="o_test",
        page=2,
        page_size=5,
    )

    where_clause = _where_clause_sql(captured["query"])
    assert "workflow_runs.browser_session_id = 'pbs_abc123'" in where_clause
    assert "workflow_runs.organization_id = 'o_test'" in where_clause
    assert "workflow_runs.parent_workflow_run_id IS NULL" in where_clause
    assert "workflow_runs.copilot_session_id IS NULL" in where_clause
    _assert_not_filtering_ember_authored_workflows(where_clause)

    rendered = str(captured["query"].compile(compile_kwargs={"literal_binds": True}))
    assert "ORDER BY workflow_runs.created_at DESC" in rendered
    assert "LIMIT 5" in rendered
    assert "OFFSET 5" in rendered

    now = datetime(2026, 7, 22, 12, 0, tzinfo=UTC).replace(tzinfo=None)
    runs = [
        _workflow_run_model(
            workflow_run_id=f"wr_session_{i}", queued_at=now + timedelta(seconds=i), browser_session_id="pbs_test"
        )
        for i in range(4)
    ]
    foreign = _workflow_run_model(
        workflow_run_id="wr_foreign", queued_at=now, browser_session_id="pbs_test", organization_id="org_other"
    )
    child = _workflow_run_model(workflow_run_id="wr_child", queued_at=now, browser_session_id="pbs_test")
    child.parent_workflow_run_id = runs[0].workflow_run_id
    ember = _workflow_run_model(workflow_run_id="wr_copilot", queued_at=now, browser_session_id="pbs_test")
    ember.ember_session_id = "cps_test"
    other_session = _workflow_run_model(
        workflow_run_id="wr_other_session", queued_at=now, browser_session_id="pbs_other"
    )
    async with sqlite_db.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="wf_test", workflow_permanent_id="wpid_test", title="test", workflow_definition={}
            )
        )
        session.add_all([*runs, foreign, child, ember, other_session])
        session.add_all(
            [
                WorkflowRunAttemptModel(
                    workflow_run_id=run.workflow_run_id,
                    organization_id="org_test",
                    attempt_number=number,
                    status="queued" if number == 2 else "failed",
                )
                for run in runs
                for number in (1, 2)
            ]
        )
        await session.commit()
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    statements, listener = _capture_sql(sqlite_engine)
    try:
        page = await workflow_service_module.WorkflowService().get_workflow_runs_for_browser_session(
            browser_session_id="pbs_test", organization_id="org_test", page=2, page_size=2
        )
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", listener)

    assert [run.workflow_run_id for run in page] == ["wr_session_1", "wr_session_0"]
    assert [run.attempt for run in page] == [2, 2]
    assert len([statement for statement in statements if "FROM workflow_run_attempts" in statement]) == 1


@pytest.mark.asyncio
async def test_get_last_queued_workflow_run_lane_includes_session_rows_on_request_and_unstarted_reservations(
    sqlite_db: AgentDB,
) -> None:
    created_at = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add(
            WorkflowRunModel(
                workflow_run_id="wr_forced_prior",
                workflow_id="wf_test",
                workflow_permanent_id="wpid_test",
                organization_id="org_test",
                browser_session_id="pbs_forced",
                status=WorkflowRunStatus.queued.value,
                sequential_key="cred_a",
                created_at=created_at,
                modified_at=created_at,
                queued_at=created_at,
            )
        )
        # A marked run is reserved as running before it starts; the started one is newer, so a raw
        # running match would return it instead of the reservation.
        for run_id, started_at, minutes in (("wr_reserved", None, 1), ("wr_reserved_started", created_at, 2)):
            session.add(
                WorkflowRunModel(
                    workflow_run_id=run_id,
                    workflow_id="wf_test",
                    workflow_permanent_id="wpid_reserved",
                    organization_id="org_test",
                    status=WorkflowRunStatus.running.value,
                    otp_request_id=f"otpr_{run_id}",
                    started_at=started_at,
                    sequential_key="key_reserved",
                    created_at=created_at,
                    modified_at=created_at + timedelta(minutes=minutes),
                    queued_at=created_at,
                )
            )
        await session.commit()

    reserved_predecessor = await sqlite_db.workflow_runs.get_last_queued_workflow_run(
        "wpid_reserved",
        "org_test",
        "key_reserved",
    )
    assert reserved_predecessor is not None
    assert reserved_predecessor.workflow_run_id == "wr_reserved"

    default_result = await sqlite_db.workflow_runs.get_last_queued_workflow_run(
        "wpid_test",
        "org_test",
        "cred_a",
    )
    included_result = await sqlite_db.workflow_runs.get_last_queued_workflow_run(
        "wpid_test",
        "org_test",
        "cred_a",
        include_browser_session_rows=True,
    )

    assert default_result is None
    assert included_result is not None
    assert included_result.workflow_run_id == "wr_forced_prior"


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_forced_key_lane_includes_session_rows(
    sqlite_db: AgentDB,
) -> None:
    prior_queued_at = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)
    self_queued_at = datetime(2026, 7, 4, 12, 1, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _persistent_browser_session_model(persistent_browser_session_id="pbs_prior"),
                _persistent_browser_session_model(persistent_browser_session_id="pbs_self"),
                _workflow_run_model(
                    workflow_run_id="wr_prior",
                    browser_session_id="pbs_prior",
                    sequential_key="cred_a",
                    queued_at=prior_queued_at,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_self",
                    browser_session_id="pbs_self",
                    sequential_key="cred_a",
                    queued_at=self_queued_at,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")

    assert blocker is not None
    assert blocker.workflow_run_id == "wr_prior"


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_prior_forced_visible_to_later_forced(
    sqlite_db: AgentDB,
) -> None:
    prior_queued_at = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)
    self_queued_at = datetime(2026, 7, 4, 12, 1, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _persistent_browser_session_model(persistent_browser_session_id="pbs_forced_prior"),
                _persistent_browser_session_model(persistent_browser_session_id="pbs_forced_self"),
                _workflow_run_model(
                    workflow_run_id="wr_forced_prior",
                    browser_session_id="pbs_forced_prior",
                    sequential_key="cred_a",
                    queued_at=prior_queued_at,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_forced_self",
                    browser_session_id="pbs_forced_self",
                    sequential_key="cred_a",
                    queued_at=self_queued_at,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_forced_self")

    assert blocker is not None
    assert blocker.workflow_run_id == "wr_forced_prior"


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_forced_whole_workflow_lane_includes_session_rows(
    sqlite_db: AgentDB,
) -> None:
    prior_queued_at = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)
    self_queued_at = datetime(2026, 7, 4, 12, 1, tzinfo=timezone.utc)

    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _persistent_browser_session_model(persistent_browser_session_id="pbs_prior"),
                _persistent_browser_session_model(persistent_browser_session_id="pbs_self"),
                _workflow_run_model(
                    workflow_run_id="wr_prior",
                    browser_session_id="pbs_prior",
                    queued_at=prior_queued_at,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_self",
                    browser_session_id="pbs_self",
                    queued_at=self_queued_at,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")

    assert blocker is not None
    assert blocker.workflow_run_id == "wr_prior"


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_scans_earlier_active_same_key() -> None:
    """SKY-10799: the sequential gate scans ALL earlier-queued same-key runs still in flight
    (queued/running/paused) — not a single depends_on edge — so it holds under a forest-shaped
    graph or a canceled predecessor. Earlier = (queued_at, id) strictly before self; queued_at
    is stamped under the submit lock, so it is the true queue order even when creation order
    diverges from submission order."""
    fake_run = MagicMock()
    fake_run.workflow_run_id = "wr_self"
    fake_run.organization_id = "o_test"
    fake_run.workflow_permanent_id = "wpid_test"
    fake_run.sequential_credential_id = None
    fake_run.sequential_key = "cred_test-sequential-key"
    fake_run.browser_session_id = None
    fake_run.browser_address = None
    fake_run.created_at = datetime(2026, 6, 8, 18, 53, 48, tzinfo=timezone.utc)
    fake_run.queued_at = datetime(2026, 6, 8, 18, 53, 50, tzinfo=timezone.utc)

    calls: list[Any] = []

    async def _scalars(query: Any) -> Any:
        calls.append(query)
        # 1st query loads the run itself; 2nd is the gate scan we assert on.
        return _Result(fake_run) if len(calls) == 1 else _Result(None)

    session = MagicMock()
    session.scalars = AsyncMock(side_effect=_scalars)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    blocker = await repo.get_blocking_sequential_workflow_run("wr_self")
    assert blocker is None

    gate_query = calls[1]
    where_clause = _where_clause_sql(gate_query)
    rendered = str(gate_query.compile(compile_kwargs={"literal_binds": True}))

    # scoped to the same wpid + key, ignoring browser-session runs
    assert "workflow_runs.workflow_permanent_id = 'wpid_test'" in where_clause
    assert "workflow_runs.sequential_key = 'cred_test-sequential-key'" in where_clause
    assert "workflow_runs.browser_session_id IS NULL" in where_clause
    assert "workflow_runs.organization_id = 'o_test'" in where_clause
    # only genuinely in-flight runs block; `created` and terminal statuses do not
    assert "'queued'" in where_clause and "'running'" in where_clause and "'paused'" in where_clause
    assert "'created'" not in where_clause and "'completed'" not in where_clause
    # earlier-queued by (queued_at, id), never created_at, and FIFO order so the
    # earliest blocker surfaces; unqueued rows can't block
    assert "workflow_runs.queued_at IS NOT NULL" in where_clause
    assert "workflow_runs.queued_at <" in where_clause
    assert "workflow_runs.created_at" not in where_clause
    assert "workflow_runs.workflow_run_id < 'wr_self'" in where_clause
    assert "ORDER BY workflow_runs.queued_at ASC" in rendered


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_prefers_browser_session_lane() -> None:
    """The gate's lane resolution must mirror enqueue priority (browser_session_id >
    browser_address > sequential_key): a non-debug run carrying both a browser session and a
    sequential_key chains on the session lane at enqueue, so the gate must scan that
    same lane or it can miss its actual blocker."""
    fake_run = MagicMock()
    fake_run.workflow_run_id = "wr_self"
    fake_run.organization_id = "o_test"
    fake_run.workflow_permanent_id = "wpid_test"
    fake_run.sequential_credential_id = None
    fake_run.sequential_key = "cred_test-sequential-key"
    fake_run.browser_session_id = "pbs_test"
    fake_run.debug_session_id = None
    fake_run.browser_address = None
    fake_run.created_at = datetime(2026, 6, 8, 18, 53, 48, tzinfo=timezone.utc)
    fake_run.queued_at = datetime(2026, 6, 8, 18, 53, 50, tzinfo=timezone.utc)

    calls: list[Any] = []
    persistent_browser_session = MagicMock()
    persistent_browser_session.runnable_type = "user_browser_session"

    async def _scalars(query: Any) -> Any:
        calls.append(query)
        if len(calls) == 1:
            return _Result(fake_run)
        if len(calls) == 2:
            return _Result(persistent_browser_session)
        return _Result(None)

    session = MagicMock()
    session.scalars = AsyncMock(side_effect=_scalars)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_blocking_sequential_workflow_run("wr_self")

    where_clause = _where_clause_sql(calls[2])
    assert "workflow_runs.browser_session_id = 'pbs_test'" in where_clause
    assert "sequential_key" not in where_clause


@pytest.mark.asyncio
async def test_get_blocking_sequential_workflow_run_debug_session_uses_key_lane() -> None:
    """A debug-session run carries a browser_session_id but enqueue keeps it out of the
    browser-session lane (is_browser_session_workflow requires not debug_session_id). The gate
    must do the same, or the debug run scans only its own session and misses an earlier same-key
    run — the SKY-10799 regression."""
    fake_run = MagicMock()
    fake_run.workflow_run_id = "wr_self"
    fake_run.organization_id = "o_test"
    fake_run.workflow_permanent_id = "wpid_test"
    fake_run.sequential_credential_id = None
    fake_run.sequential_key = "cred_test-sequential-key"
    fake_run.browser_session_id = "pbs_test"
    fake_run.debug_session_id = "dbg_test"
    fake_run.browser_address = None
    fake_run.created_at = datetime(2026, 6, 8, 18, 53, 48, tzinfo=timezone.utc)
    fake_run.queued_at = datetime(2026, 6, 8, 18, 53, 50, tzinfo=timezone.utc)

    calls: list[Any] = []

    async def _scalars(query: Any) -> Any:
        calls.append(query)
        return _Result(fake_run) if len(calls) == 1 else _Result(None)

    session = MagicMock()
    session.scalars = AsyncMock(side_effect=_scalars)

    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_blocking_sequential_workflow_run("wr_self")

    where_clause = _where_clause_sql(calls[1])
    assert "workflow_runs.sequential_key = 'cred_test-sequential-key'" in where_clause
    assert "workflow_runs.browser_session_id IS NULL" in where_clause
    assert "workflow_runs.browser_session_id = 'pbs_test'" not in where_clause


@pytest.mark.asyncio
async def test_get_last_queued_workflow_run_admits_credential_composed_session_row(sqlite_db: AgentDB) -> None:
    # A credential-composed predecessor carries a browser_session_id but is a K-lane occupant by the
    # PR's gate contract, so the legacy K lookup must admit it. A plain (non-credential) session+K row
    # stays excluded even though it is later-modified — legacy session-lane priority is preserved.
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_cred_session",
                    browser_session_id="pbs_cred",
                    sequential_key="K",
                    sequential_credential_id="cred_a",
                    queued_at=early,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_plain_session",
                    browser_session_id="pbs_plain",
                    sequential_key="K",
                    queued_at=late,
                ),
            ]
        )
        await session.commit()

    result = await sqlite_db.workflow_runs.get_last_queued_workflow_run("wpid_test", "org_test", "K")

    assert result is not None
    assert result.workflow_run_id == "wr_cred_session"


@pytest.mark.asyncio
async def test_composed_lane_predecessor_queries_limit_each_index_candidate() -> None:
    captured: list[Any] = []

    async def _scalars(query: Any) -> Any:
        captured.append(query)
        return _Result(None)

    session = MagicMock()
    session.scalars = AsyncMock(side_effect=_scalars)
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_last_queued_workflow_run("wpid_test", "o_test", "K")
    await repo.get_last_running_workflow_run("wpid_test", "o_test", "K")

    assert len(captured) == 4
    for query in captured:
        rendered = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "LIMIT 1" in rendered


@pytest.mark.asyncio
async def test_get_last_queued_workflow_run_can_keep_legacy_batch_predecessor(sqlite_db: AgentDB) -> None:
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        legacy = _workflow_run_model(
            workflow_run_id="wr_batch_legacy",
            sequential_key="K",
            queued_at=early,
        )
        credential = _workflow_run_model(
            workflow_run_id="wr_credential_newer",
            browser_session_id="pbs_cred",
            sequential_key="K",
            sequential_credential_id="cred_a",
            queued_at=late,
        )
        legacy.modified_at = early
        credential.modified_at = late
        session.add_all([legacy, credential])
        await session.commit()

    cross_lane = await sqlite_db.workflow_runs.get_last_queued_workflow_run("wpid_test", "org_test", "K")
    legacy_only = await sqlite_db.workflow_runs.get_last_queued_workflow_run(
        "wpid_test",
        "org_test",
        "K",
        include_credential_composed_rows=False,
    )

    assert cross_lane is not None
    assert cross_lane.workflow_run_id == "wr_credential_newer"
    assert legacy_only is not None
    assert legacy_only.workflow_run_id == "wr_batch_legacy"


@pytest.mark.asyncio
async def test_get_last_running_workflow_run_admits_credential_composed_session_row(sqlite_db: AgentDB) -> None:
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        cred = _workflow_run_model(
            workflow_run_id="wr_cred_session",
            browser_session_id="pbs_cred",
            sequential_key="K",
            sequential_credential_id="cred_a",
            status=WorkflowRunStatus.running.value,
            queued_at=early,
        )
        cred.started_at = early
        plain = _workflow_run_model(
            workflow_run_id="wr_plain_session",
            browser_session_id="pbs_plain",
            sequential_key="K",
            status=WorkflowRunStatus.running.value,
            queued_at=late,
        )
        plain.started_at = late
        session.add_all([cred, plain])
        await session.commit()

    result = await sqlite_db.workflow_runs.get_last_running_workflow_run("wpid_test", "org_test", "K")

    assert result is not None
    assert result.workflow_run_id == "wr_cred_session"


@pytest.mark.asyncio
@pytest.mark.parametrize("pred_status", [WorkflowRunStatus.queued.value, WorkflowRunStatus.running.value])
async def test_gate_noncredential_key_blocks_on_credential_composed_session_predecessor(
    sqlite_db: AgentDB, pred_status: str
) -> None:
    # A later non-credential K run must see and wait on an earlier credential+session+K occupant,
    # for both queued and running predecessors — the gate's non-credential K branch admits it.
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_pred",
                    browser_session_id="pbs_pred",
                    sequential_key="K",
                    sequential_credential_id="cred_a",
                    status=pred_status,
                    queued_at=early,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_self",
                    sequential_key="K",
                    queued_at=late,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")

    assert blocker is not None
    assert blocker.workflow_run_id == "wr_pred"


@pytest.mark.asyncio
async def test_gate_noncredential_whole_workflow_blocks_on_credential_composed_session_predecessor(
    sqlite_db: AgentDB,
) -> None:
    # A later non-credential whole-workflow run must see and wait on an earlier credential+session
    # occupant of the same wpid — the gate's non-credential whole-workflow branch admits it.
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_pred",
                    browser_session_id="pbs_pred",
                    sequential_credential_id="cred_a",
                    queued_at=early,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_self",
                    queued_at=late,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")

    assert blocker is not None
    assert blocker.workflow_run_id == "wr_pred"


@pytest.mark.asyncio
async def test_gate_noncredential_key_ignores_plain_session_predecessor(sqlite_db: AgentDB) -> None:
    # Legacy-priority regression pin (stays green before and after): a plain non-credential session+K
    # row must remain invisible to a later non-credential K run — the OR admits only credential rows.
    early = datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc)
    late = datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _workflow_run_model(
                    workflow_run_id="wr_plain_session",
                    browser_session_id="pbs_plain",
                    sequential_key="K",
                    queued_at=early,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_self",
                    sequential_key="K",
                    queued_at=late,
                ),
            ]
        )
        await session.commit()

    blocker = await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")

    assert blocker is None


def _capture_sql(engine: AsyncEngine) -> tuple[list[str], Any]:
    """Collect every SQL statement emitted on the engine so a test can assert query shape."""
    statements: list[str] = []

    def _on_execute(conn: Any, cursor: Any, statement: str, *args: Any) -> None:  # noqa: ANN401
        statements.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _on_execute)
    return statements, _on_execute


# The de-indexing OR the legacy partial index (ix_workflow_runs_sequential_key_lookup, partial on
# `browser_session_id IS NULL`) can no longer serve. A regex, not a substring, so column-order or
# alias changes in the compiled SQL cannot silently let the OR slip back in.
_DEINDEXING_OR = re.compile(
    r"browser_session_id IS NULL\s+OR\s+\S*sequential_credential_id IS NOT NULL",
    re.IGNORECASE,
)


@pytest.mark.asyncio
async def test_get_last_queued_workflow_run_keeps_legacy_lane_index_eligible(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine
) -> None:
    # The non-session lookup must scan the legacy lane with a standalone `browser_session_id IS
    # NULL` (index-eligible via ix_workflow_runs_sequential_key_lookup), never ORed with
    # `sequential_credential_id IS NOT NULL` — that OR de-indexes the high-write lookup.
    statements, listener = _capture_sql(sqlite_engine)
    try:
        await sqlite_db.workflow_runs.get_last_queued_workflow_run("wpid_test", "org_test", "K")
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", listener)

    lookups = [s for s in statements if "FROM workflow_runs" in s and "browser_session_id IS NULL" in s]
    assert lookups, "expected a legacy-lane lookup that filters browser_session_id IS NULL"
    for statement in statements:
        assert not _DEINDEXING_OR.search(statement), f"legacy lane de-indexed by widened OR: {statement}"


@pytest.mark.asyncio
async def test_get_last_running_workflow_run_keeps_legacy_lane_index_eligible(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine
) -> None:
    statements, listener = _capture_sql(sqlite_engine)
    try:
        await sqlite_db.workflow_runs.get_last_running_workflow_run("wpid_test", "org_test", "K")
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", listener)

    lookups = [s for s in statements if "FROM workflow_runs" in s and "browser_session_id IS NULL" in s]
    assert lookups, "expected a legacy-lane lookup that filters browser_session_id IS NULL"
    for statement in statements:
        assert not _DEINDEXING_OR.search(statement), f"legacy lane de-indexed by widened OR: {statement}"


@pytest.mark.asyncio
async def test_gate_noncredential_key_lane_keeps_index_eligible_shape(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine
) -> None:
    # The gate's non-credential sequential_key branch admits credential-composed predecessors, but must
    # do so without ORing the credential predicate into the keyed lane scan (which de-indexes it).
    async with sqlite_db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id="wr_self",
                sequential_key="K",
                queued_at=datetime(2026, 7, 22, 11, 0, tzinfo=timezone.utc),
            )
        )
        await session.commit()

    statements, listener = _capture_sql(sqlite_engine)
    try:
        await sqlite_db.workflow_runs.get_blocking_sequential_workflow_run("wr_self")
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", listener)

    for statement in statements:
        assert not _DEINDEXING_OR.search(statement), f"gate keyed lane de-indexed by widened OR: {statement}"


@pytest.mark.asyncio
async def test_wake_candidates_share_credential_lane_by_gate_ticket(sqlite_db: AgentDB) -> None:
    # Excluded peers are all same-credential so any predicate regression (org scope, queued-only
    # status, queued-after ordering) would surface as an extra or misordered candidate.
    early_at = datetime(2026, 8, 4, 9, 0, tzinfo=timezone.utc)
    done_at = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    next_at = datetime(2026, 8, 4, 11, 0, tzinfo=timezone.utc)
    third_at = datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc)
    fourth_at = datetime(2026, 8, 4, 13, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _credential_run("wr_fan_done", done_at, "cred_f", status=WorkflowRunStatus.completed.value),
                _credential_run("wr_fan_before", early_at, "cred_f"),
                _credential_run("wr_fan_other_org", next_at, "cred_f", organization_id="org_other"),
                _credential_run("wr_fan_running", next_at, "cred_f", status=WorkflowRunStatus.running.value),
                _credential_run("wr_fan_next", next_at, "cred_f"),
                _credential_run("wr_fan_third", third_at, "cred_f"),
                _credential_run("wr_fan_fourth", fourth_at, "cred_f"),
            ]
        )
        await session.commit()

    waiters = await sqlite_db.workflow_runs.get_queued_runs_sharing_sequential_lanes("wr_fan_done")

    assert [w.workflow_run_id for w in waiters] == ["wr_fan_next", "wr_fan_third"]


@pytest.mark.asyncio
async def test_wake_candidates_cover_run_sequentially_whole_workflow(sqlite_db: AgentDB) -> None:
    # A different-credential waiter in a run_sequentially workflow has no depends_on edge and no
    # shared credential/key, so only the whole-workflow lane can wake it; a plain session row
    # fails the lane's admission condition.
    done_at = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    next_at = datetime(2026, 8, 4, 11, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id="wf_seq_wake",
                workflow_permanent_id="wpid_ws_wake",
                title="seq",
                workflow_definition={},
                run_sequentially=True,
            )
        )
        session.add_all(
            [
                _credential_run(
                    "wr_wsw_done",
                    done_at,
                    "cred_p",
                    workflow_permanent_id="wpid_ws_wake",
                    workflow_id="wf_seq_wake",
                    status=WorkflowRunStatus.completed.value,
                ),
                _credential_run(
                    "wr_wsw_next", next_at, "cred_q", workflow_permanent_id="wpid_ws_wake", workflow_id="wf_seq_wake"
                ),
                _workflow_run_model(
                    workflow_run_id="wr_wsw_plain_session",
                    queued_at=next_at,
                    workflow_permanent_id="wpid_ws_wake",
                    workflow_id="wf_seq_wake",
                    browser_session_id="pbs_wsw_plain",
                ),
            ]
        )
        await session.commit()

    waiters = await sqlite_db.workflow_runs.get_queued_runs_sharing_sequential_lanes("wr_wsw_done")

    assert [w.workflow_run_id for w in waiters] == ["wr_wsw_next"]


@pytest.mark.asyncio
async def test_wake_candidates_merge_lanes_and_keep_the_earliest(sqlite_db: AgentDB) -> None:
    # The key-lane waiter is queued earlier than the credential-lane waiter, so the cross-lane
    # merge must return it first; the later credential waiter survives because the merge never
    # truncates across lanes (only the per-lane limit applies).
    done_at = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    key_at = datetime(2026, 8, 4, 10, 30, tzinfo=timezone.utc)
    cred_at = datetime(2026, 8, 4, 11, 0, tzinfo=timezone.utc)
    late_at = datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _credential_run(
                    "wr_merge_done",
                    done_at,
                    "cred_m",
                    workflow_permanent_id="wpid_merge",
                    sequential_key="KM",
                    status=WorkflowRunStatus.completed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_merge_key",
                    queued_at=key_at,
                    workflow_permanent_id="wpid_merge",
                    sequential_key="KM",
                ),
                _credential_run("wr_merge_cred", cred_at, "cred_m", workflow_permanent_id="wpid_other_merge"),
                _credential_run("wr_merge_late", late_at, "cred_m", workflow_permanent_id="wpid_other_merge"),
            ]
        )
        await session.commit()

    waiters = await sqlite_db.workflow_runs.get_queued_runs_sharing_sequential_lanes("wr_merge_done")

    assert [w.workflow_run_id for w in waiters] == ["wr_merge_key", "wr_merge_cred", "wr_merge_late"]


@pytest.mark.asyncio
async def test_wake_candidates_signal_every_lane_head(sqlite_db: AgentDB) -> None:
    # A predecessor in three lanes (credential, browser session, workflow+key) with three distinct
    # lane heads: a global cap of 2 would drop the latest-queued lane's head, which has no
    # depends_on edge and would sleep until the fallback poll instead of starting.
    done_at = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
    key_at = datetime(2026, 8, 4, 10, 30, tzinfo=timezone.utc)
    cred_at = datetime(2026, 8, 4, 11, 0, tzinfo=timezone.utc)
    sess_at = datetime(2026, 8, 4, 11, 30, tzinfo=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                _credential_run(
                    "wr_tri_done",
                    done_at,
                    "cred_t",
                    browser_session_id="pbs_shared",
                    workflow_permanent_id="wpid_tri",
                    sequential_key="KT",
                    status=WorkflowRunStatus.completed.value,
                ),
                _workflow_run_model(
                    workflow_run_id="wr_tri_key",
                    queued_at=key_at,
                    workflow_permanent_id="wpid_tri",
                    sequential_key="KT",
                ),
                _credential_run("wr_tri_cred", cred_at, "cred_t", workflow_permanent_id="wpid_other_tri"),
                _workflow_run_model(
                    workflow_run_id="wr_tri_sess",
                    queued_at=sess_at,
                    browser_session_id="pbs_shared",
                    workflow_permanent_id="wpid_other_tri2",
                ),
            ]
        )
        await session.commit()

    waiters = await sqlite_db.workflow_runs.get_queued_runs_sharing_sequential_lanes("wr_tri_done")

    assert [w.workflow_run_id for w in waiters] == ["wr_tri_key", "wr_tri_cred", "wr_tri_sess"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "stale",
        "young",
        "boundary",
        "running_run",
        "terminal_run",
        "unstarted_run",
        "queued_attempt",
        "unstarted_attempt",
        "decided_attempt",
        "wrong_organization",
        "wrong_attempt",
        "mismatched_organization",
        "missing_run",
    ],
)
async def test_stale_dispatch_claim_release_is_conditional_and_reclaimable(
    sqlite_db: AgentDB, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    monkeypatch.setattr(attempts_repository_module, "naive_utc_now", lambda: now)
    cutoff = now - timedelta(seconds=max(600, LEASE_TAKEOVER_SECONDS))
    old = cutoff - timedelta(seconds=1)
    run = _workflow_run_model(workflow_run_id="wr_dispatch", queued_at=old)
    run.started_at = old
    run.modified_at = old
    attempt = WorkflowRunAttemptModel(
        workflow_run_id=run.workflow_run_id,
        organization_id=run.organization_id,
        attempt_number=2,
        status="running",
        started_at=old,
        modified_at=old,
    )
    if scenario in {"young", "boundary"}:
        attempt.modified_at = cutoff + timedelta(seconds=1 if scenario == "young" else 0)
    elif scenario == "running_run":
        run.status = "running"
    elif scenario == "terminal_run":
        run.status = "failed"
    elif scenario == "unstarted_run":
        run.started_at = None
    elif scenario == "queued_attempt":
        attempt.status = "queued"
    elif scenario == "unstarted_attempt":
        attempt.started_at = None
    elif scenario == "decided_attempt":
        attempt.retry_decision = "final"
    elif scenario == "mismatched_organization":
        attempt.organization_id = "org_other"
    async with sqlite_db.Session() as session:
        if scenario != "missing_run":
            session.add(run)
        session.add(attempt)
        await session.commit()

    async def snapshot() -> tuple[object, ...]:
        async with sqlite_db.Session() as session:
            current_run = await session.get(WorkflowRunModel, "wr_dispatch")
            current_attempt = await session.get(WorkflowRunAttemptModel, ("wr_dispatch", 2))
            assert current_attempt is not None
            return (
                (current_run.status, current_run.started_at, current_run.modified_at) if current_run else None,
                current_attempt.status,
                current_attempt.started_at,
                current_attempt.modified_at,
                current_attempt.retry_decision,
            )

    before = await snapshot()
    candidates = await sqlite_db.workflow_run_attempts.list_stale_dispatch_claims(cutoff.replace(tzinfo=UTC))
    assert bool(candidates) == (scenario in {"stale", "wrong_organization", "wrong_attempt"})
    released = await sqlite_db.workflow_run_attempts.release_stale_dispatch_claim(
        "wr_dispatch",
        "org_other" if scenario == "wrong_organization" else "org_test",
        3 if scenario == "wrong_attempt" else 2,
        stale_before=cutoff.replace(tzinfo=UTC),
    )
    assert released is (scenario == "stale")
    if not released:
        assert await snapshot() == before
        return
    assert await snapshot() == (("queued", None, now), "queued", None, now, None)
    assert not await sqlite_db.workflow_run_attempts.release_stale_dispatch_claim(
        "wr_dispatch", "org_test", 2, stale_before=cutoff
    )
    stamp = await sqlite_db.workflow_run_attempts.claim_prepared_attempt_execution("wr_dispatch", "org_test", 2)
    assert stamp == now
    assert await snapshot() == (("queued", now, now), "running", now, now, None)
    assert await sqlite_db.workflow_run_attempts.claim_prepared_attempt_execution("wr_dispatch", "org_test", 2) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("run_status", [WorkflowRunStatus.canceled.value, WorkflowRunStatus.queued.value])
async def test_recovery_selects_never_started_attempts_of_terminal_runs(sqlite_db: AgentDB, run_status: str) -> None:
    # A cancel that lands before mark_attempt_started leaves a created row with no started_at; the
    # terminal run still owes its cleanup and webhook, so recovery must see the row.
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1)
    run = _workflow_run_model(workflow_run_id="wr_never_started", queued_at=old, status=run_status)
    attempt = WorkflowRunAttemptModel(
        workflow_run_id=run.workflow_run_id,
        organization_id=run.organization_id,
        attempt_number=1,
        status="created",
        modified_at=old,
    )
    async with sqlite_db.Session() as session:
        session.add_all([run, attempt])
        await session.commit()

    candidates = await sqlite_db.workflow_run_attempts.list_attempts_needing_recovery(
        datetime.now(UTC) - timedelta(seconds=LEASE_TAKEOVER_SECONDS)
    )

    expected = ["wr_never_started"] if run_status == WorkflowRunStatus.canceled.value else []
    assert [candidate.workflow_run_id for candidate in candidates] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("started_after_selection", [False, True])
async def test_prepared_recovery_failure_is_conditional_on_unstarted_queued_run(
    sqlite_db: AgentDB, started_after_selection: bool
) -> None:
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1)
    run = _workflow_run_model(workflow_run_id="wr_prepared_recovery", queued_at=old)
    attempt = WorkflowRunAttemptModel(
        workflow_run_id=run.workflow_run_id,
        organization_id=run.organization_id,
        attempt_number=2,
        status="queued",
        modified_at=old,
    )
    task_run = _task_run_model(
        run_id=run.workflow_run_id,
        created_at=old.replace(tzinfo=UTC),
        workflow_permanent_id="wpid_test",
        status=WorkflowRunStatus.queued.value,
    )
    async with sqlite_db.Session() as session:
        session.add_all([run, attempt, task_run])
        await session.commit()
    candidates = await sqlite_db.workflow_run_attempts.list_attempts_needing_recovery(
        datetime.now(UTC) - timedelta(seconds=LEASE_TAKEOVER_SECONDS)
    )
    assert [candidate.workflow_run_id for candidate in candidates] == ["wr_prepared_recovery"]
    if started_after_selection:
        async with sqlite_db.Session() as session:
            current = await session.get(WorkflowRunModel, "wr_prepared_recovery")
            assert current is not None
            # Keep queued to prove started_at independently fences the failure UPDATE.
            current.started_at = datetime.now(UTC).replace(tzinfo=None)
            await session.commit()
    claimed = await sqlite_db.workflow_run_attempts.fail_prepared_workflow_run(
        "wr_prepared_recovery", "org_test", 2, "execution absent"
    )
    assert claimed is not started_after_selection
    assert not await sqlite_db.workflow_run_attempts.fail_prepared_workflow_run(
        "wr_prepared_recovery", "org_test", 2, "execution absent"
    )
    async with sqlite_db.Session() as session:
        current = await session.get(WorkflowRunModel, "wr_prepared_recovery")
        assert current is not None
        assert current.status == ("queued" if started_after_selection else "failed")
        mirrored = await session.get(TaskRunModel, "tr_wr_prepared_recovery")
        assert mirrored is not None
        # The runs list reads finished_at from this mirror; the abandon must write it in the same transaction.
        assert (mirrored.status, mirrored.finished_at is not None) == (
            ("queued", False) if started_after_selection else ("failed", True)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("labels_only", [False, True])
async def test_oss_run_with_unpersisted_block_outputs_abandons_retry(
    sqlite_db: AgentDB, monkeypatch: pytest.MonkeyPatch, labels_only: bool
) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    run_model = _workflow_run_model(workflow_run_id="wr_scoped_inputs", queued_at=now, status="failed")
    async with sqlite_db.Session() as session:
        session.add(run_model)
        await session.commit()
    await sqlite_db.workflow_run_attempts.create_attempt("wr_scoped_inputs", "org_test", 1, "queued")
    run = await sqlite_db.workflow_runs.get_workflow_run("wr_scoped_inputs", organization_id="org_test")
    assert run is not None
    workflow = SimpleNamespace(
        workflow_definition=SimpleNamespace(
            retry_policy=WorkflowRetryPolicy.model_validate({"retry_on": [{"status": "failed"}]})
        )
    )
    svc = workflow_service_module.WorkflowService()
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", svc)
    monkeypatch.setattr(svc, "get_workflow", AsyncMock(return_value=workflow))
    monkeypatch.setattr(svc, "get_workflow_by_workflow_run_id", AsyncMock(return_value=workflow))
    monkeypatch.setattr(app.AGENT_FUNCTION, "is_block_scoped_workflow_run", AsyncMock(return_value=False))
    assert await is_retry_eligible_run(run, "org_test")
    execute = AsyncMock(return_value=run)
    monkeypatch.setattr(svc, "execute_workflow", execute)
    release = AsyncMock(return_value="released")
    monkeypatch.setattr(svc, "_run_terminal_side_effects_with_retries", release)
    prepare = AsyncMock()
    monkeypatch.setattr(workflow_service_module, "prepare_next_attempt_result", prepare)

    await svc.execute_workflow_with_retries(
        workflow_run_id=run.workflow_run_id,
        api_key=None,
        organization=SimpleNamespace(organization_id="org_test"),
        block_labels=["selected"] if labels_only else None,
        block_outputs=None if labels_only else {"caller_output": {"value": "original"}},
    )

    execute.assert_awaited_once()
    assert execute.await_args.kwargs["block_labels"] == (["selected"] if labels_only else None)
    assert execute.await_args.kwargs["block_outputs"] == (
        None if labels_only else {"caller_output": {"value": "original"}}
    )
    prepare.assert_not_awaited()
    attempts = await sqlite_db.workflow_run_attempts.get_attempts(run.workflow_run_id)
    assert len(attempts) == 1
    assert attempts[0].retry_decision == "abandoned"
    assert attempts[0].decision_reason == "unrecoverable_block_outputs"
    assert attempts[0].finished_at is not None
    release.assert_awaited_once()
    assert release.await_args.args[1].retry is False


@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["running", "unknown", "absent", "terminal", "error"])
@pytest.mark.parametrize("prepared_during_check", [False, True])
async def test_stale_retry_recovery_checks_ownership_and_decision_cas(
    sqlite_db: AgentDB, monkeypatch: pytest.MonkeyPatch, ownership: str, prepared_during_check: bool
) -> None:
    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=LEASE_TAKEOVER_SECONDS + 1)
    run = _workflow_run_model(workflow_run_id="wr_stale_owned", queued_at=old, status="failed")
    attempt = WorkflowRunAttemptModel(
        workflow_run_id="wr_stale_owned",
        organization_id=run.organization_id,
        attempt_number=1,
        status="failed",
        retry_decision="retry",
        next_attempt_at=old,
        finished_at=old,
    )
    async with sqlite_db.Session() as session:
        session.add_all([run, attempt])
        await session.commit()
    monkeypatch.setattr(app, "DATABASE", sqlite_db)
    svc = workflow_service_module.WorkflowService()
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", svc)
    release = AsyncMock()
    monkeypatch.setattr(svc, "_run_terminal_side_effects_with_retries", release)

    async def execution_status(_run: Any) -> str:
        if prepared_during_check:
            async with sqlite_db.Session() as session:
                current = await session.get(WorkflowRunAttemptModel, ("wr_stale_owned", 1))
                current.next_attempt_prepared_at = datetime.now(UTC).replace(tzinfo=None)
                await session.commit()
        if ownership == "error":
            raise RuntimeError("description unavailable")
        return ownership

    describe = AsyncMock(side_effect=execution_status)
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_workflow_run_execution_status", describe)
    await workflow_service_module.recover_pending_workflow_attempts(release_only=True)
    current = (await sqlite_db.workflow_run_attempts.get_attempts("wr_stale_owned"))[0]
    won = ownership in {"absent", "terminal"} and not prepared_during_check
    assert current.retry_decision == ("abandoned" if won else "retry")
    assert release.await_count == int(won)
    describe.assert_awaited_once()


@pytest.mark.asyncio
async def test_terminal_progress_fences_stale_writers_and_separates_release_kinds(sqlite_db: AgentDB) -> None:
    repo = sqlite_db.workflow_run_attempts
    await repo.create_attempt("wr_progress", "org_test", 1, "failed")
    async with sqlite_db.Session() as session:
        row = await session.get(WorkflowRunAttemptModel, ("wr_progress", 1))
        row.retry_decision = "retry"
        await session.commit()
    first_token = await repo.claim_attempt_side_effects("wr_progress", 1, kind="interim")
    assert first_token is not None
    interim: TerminalSideEffectCheckpoint = {
        "completed_effects": ["interim workflow webhook"],
        "final_hook_invoked": False,
    }
    assert await repo.save_side_effect_progress(
        "wr_progress", 1, kind="interim", expected_claim_at=first_token, progress=interim
    )
    second_token = await repo.claim_attempt_side_effects(
        "wr_progress",
        1,
        kind="interim",
        expected_claim_at=first_token,
        stale_before=first_token + timedelta(seconds=1),
    )
    assert second_token is not None and second_token != first_token
    assert not await repo.save_side_effect_progress(
        "wr_progress",
        1,
        kind="interim",
        expected_claim_at=first_token,
        progress={"completed_effects": [], "final_hook_invoked": False},
    )
    assert await repo.revoke_or_abandon_attempt("wr_progress", 1, "revoked", "cancel") is not None
    final_token = await repo.claim_attempt_side_effects("wr_progress", 1, kind="final")
    assert final_token is not None
    final: TerminalSideEffectCheckpoint = {"completed_effects": ["workflow final hook"], "final_hook_invoked": True}
    assert await repo.save_side_effect_progress(
        "wr_progress", 1, kind="final", expected_claim_at=final_token, progress=final
    )
    assert not await repo.save_side_effect_progress(
        "wr_progress", 1, kind="interim", expected_claim_at=second_token, progress=interim
    )
    row = (await repo.get_attempts("wr_progress"))[0]
    assert row.interim_side_effects_progress == interim
    assert row.final_side_effects_progress == final


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_count, unrelated_parent_links", [(0, False), (1000, False), (1000, True)])
async def test_attempt_artifact_ancestry_ignores_unrelated_history(
    sqlite_db: AgentDB, sqlite_engine: AsyncEngine, unrelated_count: int, unrelated_parent_links: bool
) -> None:
    start = datetime(2026, 7, 22, 12, tzinfo=UTC)
    successor = start + timedelta(minutes=10)
    root = "wr_ancestry"
    runs = {
        name: _workflow_run_model(workflow_run_id=name, queued_at=start)
        for name in (root, "wr_block_child", "wr_parent_child", "wr_grandchild", "wr_next_child")
    }
    runs["wr_parent_child"].parent_workflow_run_id = root
    runs["wr_grandchild"].parent_workflow_run_id = "wr_block_child"
    runs["wr_next_child"].parent_workflow_run_id = root
    async with sqlite_db.Session() as session:
        session.add(OrganizationModel(organization_id="org_test", organization_name="Test Organization"))
        await session.flush()
        session.add_all(list(runs.values()))
        for name, number in [("wr_block_child", 1), ("wr_next_child", 2)]:
            session.add(
                WorkflowRunBlockModel(
                    workflow_run_block_id=f"spawn_{name}",
                    workflow_run_id=root,
                    block_workflow_run_id=name,
                    organization_id="org_test",
                    block_type="task_v2",
                    status="completed",
                    attempt_number=number,
                )
            )
        await session.flush()
        for name in runs:
            session.add(
                TaskModel(
                    task_id=f"task_{name}",
                    workflow_run_id=name,
                    organization_id="org_test",
                    status="completed",
                    url="https://example.com",
                    attempt_number=7,
                )
            )
        await session.flush()
        for name in list(runs)[1:]:
            session.add(
                ArtifactModel(
                    artifact_id=f"artifact_{name}",
                    organization_id="org_test",
                    run_id=root,
                    workflow_run_id=name,
                    task_id=f"task_{name}",
                    artifact_type=ArtifactType.DOWNLOAD,
                    uri=f"https://example.com/{name}",
                    created_at=start if name == "wr_parent_child" else successor + timedelta(minutes=1),
                )
            )
        for name, when in [("in_window", start), ("outside_window", successor)]:
            session.add(
                ArtifactModel(
                    artifact_id=name,
                    organization_id="org_test",
                    run_id=root,
                    artifact_type=ArtifactType.DOWNLOAD,
                    uri=f"https://example.com/{name}",
                    created_at=when,
                )
            )
        for i in range(unrelated_count):
            unrelated_id = f"wr_unrelated_{i}"
            unrelated_run = _workflow_run_model(workflow_run_id=unrelated_id, queued_at=start)
            unrelated_run.parent_workflow_run_id = f"wr_unrelated_{i - 1}" if i and unrelated_parent_links else None
            session.add(unrelated_run)
            session.add(
                WorkflowRunBlockModel(
                    workflow_run_block_id=f"unrelated_block_{i}",
                    workflow_run_id=f"wr_unrelated_{i - 1}" if i else unrelated_id,
                    block_workflow_run_id=unrelated_id if i else None,
                    organization_id="org_test",
                    block_type="task_v2",
                    status="completed",
                    attempt_number=2,
                )
            )
        await session.commit()

    async with sqlite_engine.begin() as connection:
        await connection.exec_driver_sql("ANALYZE")
    statements, listener = _capture_sql(sqlite_engine)
    plans: list[str] = []

    def explain(conn: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        if statement.startswith("WITH RECURSIVE"):
            plan_cursor = conn.connection.cursor()
            try:
                plan_cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                plans.extend(row[3] for row in plan_cursor.fetchall())
            finally:
                plan_cursor.close()

    event.listen(sqlite_engine.sync_engine, "before_cursor_execute", explain)
    try:
        first = await sqlite_db.workflow_runs.get_artifacts_for_attempt(root, "org_test", 1, start, successor)
        second = await sqlite_db.workflow_runs.get_artifacts_for_attempt(root, "org_test", 2, successor, None)
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", listener)
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", explain)

    assert {artifact.artifact_id for artifact in first} == {
        "artifact_wr_block_child",
        "artifact_wr_parent_child",
        "artifact_wr_grandchild",
        "in_window",
    }
    assert {artifact.artifact_id for artifact in second} == {"artifact_wr_next_child", "outside_window"}
    assert len(statements) == 2
    if unrelated_count:
        assert any("parent_workflow_run_id=?" in plan for plan in plans), plans
        block_plans = [plan for plan in plans if "attempt_spawning_block" in plan]
        assert block_plans and all("organization_id=? AND workflow_run_id=?" in plan for plan in block_plans), plans
        assert not any(plan.startswith("SCAN attempt_child") for plan in plans), plans


@pytest.mark.asyncio
async def test_recovery_paginates_stale_undecided_terminal_runs(sqlite_db: AgentDB) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    cutoff = now - timedelta(seconds=LEASE_TAKEOVER_SECONDS)
    old = cutoff - timedelta(seconds=1)
    terminal_statuses = ["completed", "failed", "terminated", "canceled", "timed_out"]
    async with sqlite_db.Session() as session:
        for index, status in enumerate(terminal_statuses + ["running", "failed", "failed"]):
            run_id = f"wr_undecided_{index}"
            session.add(_workflow_run_model(workflow_run_id=run_id, queued_at=old, status=status))
            session.add(
                WorkflowRunAttemptModel(
                    workflow_run_id=run_id,
                    organization_id="org_test",
                    attempt_number=1,
                    status="running",
                    started_at=None if index == 7 else old,
                    modified_at=now if index == 6 else old,
                )
            )
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id="wr_undecided_0",
                organization_id="org_test",
                attempt_number=2,
                status="running",
                started_at=old,
                modified_at=old,
            )
        )
        session.add(_workflow_run_model(workflow_run_id="wr_retry_decided", queued_at=old, status="failed"))
        session.add(
            WorkflowRunAttemptModel(
                workflow_run_id="wr_retry_decided",
                organization_id="org_test",
                attempt_number=1,
                status="failed",
                retry_decision="retry",
                next_attempt_at=old - timedelta(seconds=1),
                modified_at=now,
            )
        )
        await session.commit()

    recovered: list[tuple[str, int]] = []
    cursor = None
    for _ in range(5):
        page = await sqlite_db.workflow_run_attempts.list_attempts_needing_recovery(cutoff, cursor=cursor, limit=2)
        if not page:
            break
        recovered.extend((attempt.workflow_run_id, attempt.attempt_number) for attempt in page)
        last = page[-1]
        cursor = (last.next_attempt_at or last.modified_at, last.workflow_run_id, last.attempt_number)
    # Index 7 never started but its run is terminal, so recovery still owes it the terminal effects.
    assert recovered == [
        ("wr_retry_decided", 1),
        ("wr_undecided_0", 1),
        ("wr_undecided_0", 2),
        *((f"wr_undecided_{index}", 1) for index in range(1, 5)),
        ("wr_undecided_7", 1),
    ]


@pytest.mark.asyncio
async def test_get_all_runs_v2_returns_creator_for_workflow_and_task_v2_rows(sqlite_db: AgentDB) -> None:
    now = datetime.now(tz=timezone.utc)
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                WorkflowRunModel(
                    workflow_run_id="wr_member",
                    workflow_id="w_member",
                    workflow_permanent_id="wpid_member",
                    organization_id="org_test",
                    status="completed",
                    created_by="user_member",
                ),
                WorkflowRunModel(
                    workflow_run_id="wr_task_v2",
                    workflow_id="w_task_v2",
                    workflow_permanent_id="wpid_task_v2",
                    organization_id="org_test",
                    status="completed",
                    created_by="user_prompter",
                ),
                TaskV2Model(observer_cruise_id="tsk_v2_1", organization_id="org_test", workflow_run_id="wr_task_v2"),
                TaskV2Model(
                    observer_cruise_id="tsk_v2_missing", organization_id="org_test", workflow_run_id="wr_missing"
                ),
                TaskV2Model(
                    observer_cruise_id="tsk_v2_foreign", organization_id="org_other", workflow_run_id="wr_task_v2"
                ),
                _task_run_model(run_id="wr_member", created_at=now, workflow_permanent_id="wpid_member"),
                _task_run_model(
                    run_id="tsk_v2_1",
                    created_at=now - timedelta(seconds=1),
                    workflow_permanent_id=None,
                    task_run_type=RunType.task_v2.value,
                ),
                _task_run_model(
                    run_id="tsk_v2_missing",
                    created_at=now - timedelta(seconds=2),
                    workflow_permanent_id=None,
                    task_run_type=RunType.task_v2.value,
                ),
                _task_run_model(
                    run_id="tsk_v2_foreign",
                    created_at=now - timedelta(seconds=3),
                    workflow_permanent_id=None,
                    task_run_type=RunType.task_v2.value,
                ),
            ]
        )
        await session.commit()

    rows = await sqlite_db.workflow_runs.get_all_runs_v2(organization_id="org_test")

    assert {row["run_id"]: row["created_by"] for row in rows} == {
        "wr_member": "user_member",
        "tsk_v2_1": "user_prompter",
        "tsk_v2_missing": None,
        "tsk_v2_foreign": None,
    }


@pytest.mark.asyncio
async def test_browser_session_metadata_query_is_select_only_scoped_and_includes_ember_children():
    session = MagicMock()
    result = MagicMock()
    result.mappings.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=result)
    repo = SimpleNamespace(
        Session=lambda: _SessionContext(session),
        _indexed_identifier_run_ids=WorkflowRunsRepository._indexed_identifier_run_ids,
    )
    rows = await WorkflowRunsRepository.get_workflow_metadata_for_browser_session(repo, "pbs_123", "org_1")
    assert rows == []
    query = session.execute.call_args.args[0]
    sql = str(query.compile(compile_kwargs={"literal_binds": True}))
    assert sql.startswith("SELECT ") and "LIMIT 101" in sql
    assert "workflow_runs.organization_id = 'org_1'" in sql
    assert "browser_session_id = 'pbs_123'" in sql
    assert "copilot_session_id IS NULL" not in sql and "parent_workflow_run_id IS NULL" not in sql
    assert "tasks.browser_session_id" in sql and "observer_cruises.browser_session_id" in sql
    assert "workflow_run_attempts.pinned_browser_session_id = 'pbs_123'" in sql
    assert "workflow_run_attempts.organization_id = 'org_1'" in sql
    assert set(query.selected_columns.keys()) == {
        "workflow_run_id",
        "organization_id",
        "browser_session_id",
        "workflow_permanent_id",
        "copilot_session_id",
        "status",
        "created_at",
        "finished_at",
        "credits_used",
        "cached_credits_used",
    }
    session.commit.assert_not_called()
    session.flush.assert_not_called()
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_metadata_route_reads_real_rows_with_no_reconcile_write_or_provider_call(
    sqlite_db, sqlite_engine, monkeypatch
):
    from skyvern.forge.sdk.routes import browser_sessions as browser_routes

    now = datetime(2026, 10, 7, 9, 13, tzinfo=UTC)
    ember = _workflow_run_model(workflow_run_id="wr_201", queued_at=now, browser_session_id="pbs_123", status="paused")
    ember.ember_session_id = "wcc_201"
    ember.credits_used = 7
    child = _workflow_run_model(workflow_run_id="wr_202", queued_at=now, browser_session_id="pbs_456")
    child.parent_workflow_run_id = "wr_201"
    pinned = _workflow_run_model(workflow_run_id="wr_204", queued_at=now, browser_session_id=None, status="paused")
    pinned.ember_session_id = "wcc_204"
    pinned.credits_used = 9
    foreign = _workflow_run_model(
        workflow_run_id="wr_203", queued_at=now, browser_session_id="pbs_123", organization_id="org_other"
    )
    async with sqlite_db.Session() as session:
        session.add_all(
            [
                OrganizationModel(organization_id=org, organization_name="Test Organization")
                for org in ("org_test", "org_other")
            ]
        )
        await session.flush()
        session.add(
            WorkflowModel(
                workflow_id="wf_test",
                workflow_permanent_id="wpid_test",
                title="metadata fixture",
                workflow_definition={},
                version=1,
            )
        )
        await session.flush()
        session.add_all([ember, child, foreign, pinned])
        await session.flush()
        session.add_all(
            [
                PersistentBrowserSessionModel(
                    persistent_browser_session_id="pbs_123",
                    organization_id="org_test",
                    status="retry",
                    created_at=now,
                    modified_at=now,
                    timeout_minutes=30,
                    runnable_id="wr_201",
                    browser_address="PRIVATE_TRANSPORT",
                ),
                WorkflowRunAttemptModel(
                    workflow_run_id="wr_204",
                    organization_id="org_test",
                    attempt_number=1,
                    status="paused",
                    pinned_browser_session_id="pbs_123",
                ),
                TaskModel(
                    task_id="tsk_202",
                    organization_id="org_test",
                    workflow_run_id="wr_202",
                    browser_session_id="pbs_123",
                    status="completed",
                    url="https://example.invalid/",
                ),
            ]
        )
        await session.commit()
    statements = []

    def forbid_write(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        assert statement.lstrip().upper().startswith("SELECT"), "Metadata must not write database state"

    event.listen(sqlite_engine.sync_engine, "before_cursor_execute", forbid_write)

    class Forbidden:
        def __getattr__(self, name):
            raise AssertionError("Metadata must not call lifecycle, Temporal, transport or provider functions")

    monkeypatch.setattr(
        browser_routes,
        "app",
        SimpleNamespace(
            DATABASE=sqlite_db,
            PERSISTENT_SESSIONS_MANAGER=Forbidden(),
            WORKFLOW_SERVICE=Forbidden(),
            STORAGE=Forbidden(),
            AGENT_FUNCTION=Forbidden(),
        ),
    )
    try:
        response = await browser_routes.get_browser_session_metadata(
            "pbs_123", current_org=SimpleNamespace(organization_id="org_test")
        )
        assert response.status == "retry" and response.completed_at is None
        assert {run.workflow_run_id for run in response.associated_workflow_runs} == {"wr_201", "wr_202", "wr_204"}
        by_id = {run.workflow_run_id: run for run in response.associated_workflow_runs}
        assert by_id["wr_201"].copilot_session_id == "wcc_201" and by_id["wr_201"].status == "paused"
        assert by_id["wr_201"].credits_used == 7
        assert (
            by_id["wr_202"].browser_session_id == "pbs_456"
            and by_id["wr_202"].association_browser_session_id == "pbs_123"
        )
        assert (
            by_id["wr_204"].browser_session_id is None and by_id["wr_204"].association_browser_session_id == "pbs_123"
        )
        assert by_id["wr_204"].status == "paused" and by_id["wr_204"].credits_used == 9
        assert response.association_index_complete is True and "PRIVATE_" not in response.model_dump_json()
        async with sqlite_db.Session() as session:
            after = await session.get(PersistentBrowserSessionModel, "pbs_123")
            assert after.status == "retry" and after.completed_at is None and after.timeout_minutes == 30
        assert statements
    finally:
        event.remove(sqlite_engine.sync_engine, "before_cursor_execute", forbid_write)


@pytest.mark.asyncio
@pytest.mark.parametrize(("search_seconds", "expected_fallback_seconds"), [(12, 18), (30, 0.25)])
async def test_get_all_runs_v2_splits_one_timeout_budget_across_both_search_statements(
    monkeypatch: pytest.MonkeyPatch,
    search_seconds: int,
    expected_fallback_seconds: float,
) -> None:
    # A search runs the primary query and then the workflow_runs fallback. PostgreSQL applies
    # statement_timeout per statement, so re-applying the full ceiling before the second one would let
    # the request hold its connection for twice the intended budget.
    applied: list[float] = []
    clock = [0.0]

    async def _checkout() -> None:
        clock[0] += 50  # Pool wait is outside the connection-hold budget.

    async def _record(_session: Any, seconds: float) -> None:
        applied.append(seconds)

    execute_count = 0

    async def _execute(_query: Any) -> _EmptyExecuteResult:
        nonlocal execute_count
        execute_count += 1
        if execute_count == 1:
            clock[0] += search_seconds
        return _EmptyExecuteResult()

    monkeypatch.setattr(workflow_runs_repository, "apply_statement_timeout", _record)
    monkeypatch.setattr(workflow_runs_repository, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock(side_effect=_checkout)
    session.execute = AsyncMock(side_effect=_execute)
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(organization_id="o_test", page=1, page_size=10, search_key="no-such-term")

    assert len(applied) == 2
    ceiling = workflow_runs_repository.RUNS_LIST_STATEMENT_TIMEOUT_SECONDS
    assert applied[0] == ceiling
    # The fallback gets what is left, never a fresh ceiling, and never a non-positive value that
    # PostgreSQL would read as "no timeout".
    assert applied == [ceiling, expected_fallback_seconds]
    session.connection.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_all_runs_v2_does_not_cap_unmeasured_or_indexed_query_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[float] = []

    async def _record(_session: Any, seconds: float) -> None:
        applied.append(seconds)

    monkeypatch.setattr(workflow_runs_repository, "apply_statement_timeout", _record)
    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock()
    session.execute = AsyncMock(return_value=_EmptyExecuteResult())
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_all_runs_v2(
        organization_id="o_test",
        status=["failed"],
        workflow_permanent_ids=["wpid_123"],
        failure_category="LOGIN_FAILURE",
    )
    await repo.get_all_runs_v2(organization_id="o_test", search_key="bp_123")

    assert applied == []
    session.connection.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_runs_search_caps_only_the_unindexed_free_text_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The per-workflow runs list runs the same unindexed substring arms as the global list, so its
    # free-text search has to hand the connection back instead of running to the statement timeout
    # the connection itself carries.
    applied: list[float] = []

    async def _record(_session: Any, seconds: float) -> None:
        applied.append(seconds)

    monkeypatch.setattr(workflow_runs_repository, "apply_statement_timeout", _record)
    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock()
    session.execute = AsyncMock(return_value=_EmptyExecuteResult())
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    await repo.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        search_key="no-such-term",
    )

    assert applied == [workflow_runs_repository.RUNS_LIST_STATEMENT_TIMEOUT_SECONDS]

    # An exact browser identifier resolves through indexed equality, and the other filter shapes have
    # unmeasured plans; neither takes the cap.
    await repo.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        search_key="pbs_123",
    )
    await repo.get_workflow_runs_for_workflow_permanent_id(
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        status=[WorkflowRunStatus.failed],
        error_code="LOGIN_FAILED",
    )

    assert applied == [workflow_runs_repository.RUNS_LIST_STATEMENT_TIMEOUT_SECONDS]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search_key", "expected_indexed", "expected_budget"),
    [
        ("customer-private-search", False, workflow_runs_repository.RUNS_LIST_STATEMENT_TIMEOUT_SECONDS),
        # Never capped, so it ran under the connection's own timeout rather than this budget.
        ("pbs_123", True, None),
        (_COMPLETE_RUN_ID, True, None),
    ],
)
async def test_cancelled_workflow_runs_search_is_typed_and_keeps_the_term_out_of_logs(
    search_key: str,
    expected_indexed: bool,
    expected_budget: float | None,
) -> None:
    # The route reports this cancellation, so it is raised as its own type: logging it as a
    # SQLAlchemyError would both double-report it and put the search term in reach of the log.
    failure = OperationalError(
        "SELECT ... WHERE workflow_run_parameters.value ILIKE :search_key",
        {"search_key": search_key},
        FakeQueryCanceled("canceling statement due to statement timeout"),
    )

    async def _execute(statement: Any, *_args: Any) -> _EmptyExecuteResult:
        # Only the search statement is cancelled; the budget's own set_config has to succeed.
        if "set_config" in str(statement):
            return _EmptyExecuteResult()
        raise failure

    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock()
    session.execute = AsyncMock(side_effect=_execute)
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    with capture_logs() as logs:
        with pytest.raises(RunsListSearchCanceled) as exc_info:
            await repo.get_workflow_runs_for_workflow_permanent_id(
                workflow_permanent_id="wpid_test",
                organization_id="o_test",
                search_key=search_key,
            )

    assert exc_info.value.indexed_search is expected_indexed
    assert exc_info.value.statement_timeout_seconds == expected_budget
    assert failure.hide_parameters is True
    assert search_key not in repr(logs)
    assert not any(log.get("event") == "SQLAlchemyError" for log in logs)


@pytest.mark.asyncio
async def test_cancelled_workflow_runs_read_without_a_search_stays_a_logged_server_error() -> None:
    # Only the search statement is capped and reported to the caller. Any other filter's
    # cancellation keeps the operation-tagged error line that production triage queries.
    failure = OperationalError(
        "SELECT ... WHERE tasks.errors @> :error_code",
        {"error_code": "LOGIN_FAILED"},
        FakeQueryCanceled("canceling statement due to statement timeout"),
    )
    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock()
    session.execute = AsyncMock(side_effect=failure)
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    with capture_logs() as logs:
        with pytest.raises(OperationalError):
            await repo.get_workflow_runs_for_workflow_permanent_id(
                workflow_permanent_id="wpid_test",
                organization_id="o_test",
                error_code="LOGIN_FAILED",
            )

    assert [log["operation"] for log in logs if log.get("event") == "SQLAlchemyError"] == [
        "get_workflow_runs_for_workflow_permanent_id"
    ]


@pytest.mark.asyncio
async def test_get_all_runs_v2_hides_search_parameters_on_timeout_before_retry_logging() -> None:
    search_key = "customer-private-search"
    failure = OperationalError(
        "SELECT ... WHERE searchable_text ILIKE :search_key",
        {"search_key": search_key},
        FakeQueryCanceled("canceling statement due to statement timeout"),
    )
    session = MagicMock()
    session.bind.dialect.name = "postgresql"
    session.connection = AsyncMock()
    session.execute = AsyncMock(side_effect=[_EmptyExecuteResult(), failure])
    repo = WorkflowRunsRepository(session_factory=lambda: _SessionContext(session), debug_enabled=False)

    with capture_logs() as logs:
        with pytest.raises(OperationalError) as exc_info:
            await repo.get_all_runs_v2(organization_id="o_test", search_key=search_key)

    assert exc_info.value.hide_parameters is True
    assert search_key not in repr(logs)
    assert not any(log.get("event") == "SQLAlchemyError" for log in logs)


def _final_webhook_claim_stale_before() -> datetime:
    return naive_utc_now() - timedelta(seconds=WEBHOOK_FALLBACK_GRACE_SECONDS)


async def _seed_canceled_runs(db: AgentDB, organization_id: str, finished_at: datetime, **runs: dict[str, Any]) -> None:
    async with db.Session() as session:
        for workflow_run_id, columns in runs.items():
            run = _workflow_run_model(
                workflow_run_id=workflow_run_id,
                queued_at=finished_at,
                status=WorkflowRunStatus.canceled.value,
                organization_id=organization_id,
            )
            run.finished_at = finished_at
            for column, value in columns.items():
                setattr(run, column, value)
            session.add(run)
        await session.commit()


@pytest.mark.asyncio
async def test_final_webhook_claim_has_one_winner_per_terminal_execution(
    org_scoped_db: tuple[AgentDB, AsyncEngine, str],
) -> None:
    db, _engine, organization_id = org_scoped_db
    finished_at = datetime(2026, 1, 1, 12, 0, 0)
    await _seed_canceled_runs(db, organization_id, finished_at, wr_claim_race={}, wr_claim_refinished={})

    claims = await asyncio.gather(
        *(
            db.workflow_runs.claim_final_webhook_delivery(
                "wr_claim_race",
                expected_status=WorkflowRunStatus.canceled,
                expected_finished_at=finished_at,
                stale_before=_final_webhook_claim_stale_before(),
            )
            for _ in range(5)
        )
    )
    stale_claim = await db.workflow_runs.claim_final_webhook_delivery(
        "wr_claim_refinished",
        expected_status=WorkflowRunStatus.canceled,
        expected_finished_at=finished_at - timedelta(seconds=1),
        stale_before=_final_webhook_claim_stale_before(),
    )
    other_status_claim = await db.workflow_runs.claim_final_webhook_delivery(
        "wr_claim_refinished",
        expected_status=WorkflowRunStatus.completed,
        expected_finished_at=finished_at,
        stale_before=_final_webhook_claim_stale_before(),
    )

    assert len([claim for claim in claims if claim is not None]) == 1
    assert stale_claim is None
    assert other_status_claim is None


@pytest.mark.asyncio
async def test_final_webhook_claim_takes_over_only_an_unrecorded_claim_past_the_delivery_bound(
    org_scoped_db: tuple[AgentDB, AsyncEngine, str],
) -> None:
    # A sender that died mid-delivery leaves a claim with no outcome; once it outlives any bounded delivery,
    # the next sender takes it rather than leaving the run's final webhook unsent forever.
    db, _engine, organization_id = org_scoped_db
    finished_at = datetime(2026, 1, 1, 12, 0, 0)
    abandoned_at = naive_utc_now() - timedelta(seconds=WEBHOOK_FALLBACK_GRACE_SECONDS + 1)
    await _seed_canceled_runs(
        db,
        organization_id,
        finished_at,
        wr_claim_abandoned={"webhook_delivery_finalized_at": abandoned_at},
        wr_claim_in_flight={"webhook_delivery_finalized_at": naive_utc_now()},
        wr_claim_recorded={"webhook_delivery_finalized_at": abandoned_at, "webhook_delivery_status": "delivered"},
    )

    async def claim(workflow_run_id: str) -> datetime | None:
        return await db.workflow_runs.claim_final_webhook_delivery(
            workflow_run_id,
            expected_status=WorkflowRunStatus.canceled,
            expected_finished_at=finished_at,
            stale_before=_final_webhook_claim_stale_before(),
        )

    taken_over = await claim("wr_claim_abandoned")
    # The abandoned sender's late release names its own claim, so it cannot free the claim that replaced it.
    await db.workflow_runs.release_final_webhook_delivery_claim("wr_claim_abandoned", claimed_at=abandoned_at)

    assert taken_over is not None
    assert await claim("wr_claim_abandoned") is None
    assert await claim("wr_claim_in_flight") is None
    assert await claim("wr_claim_recorded") is None


_WINDOW_START = datetime(2026, 7, 20, 12, 0, 0)
_WINDOW_END = datetime(2026, 7, 30, 12, 0, 0)


def _window_run_names(runs: list[Any], organization_id: str) -> list[str]:
    return [run.workflow_run_id.removesuffix(f"_{organization_id}") for run in runs]


async def _seed_created_at_window_runs(db: AgentDB, organization_id: str) -> None:
    # The PostgreSQL leg shares one scratch schema across tests, so primary keys are scoped to the organization.
    workflow_id = f"wf_window_{organization_id}"
    workflow_permanent_id = f"wpid_window_{organization_id}"
    created = {
        "wr_window_before": _WINDOW_START - timedelta(seconds=1),
        "wr_window_at_start": _WINDOW_START,
        "wr_window_inside": datetime(2026, 7, 25, 8, 0, 0),
        "wr_window_inside_other": datetime(2026, 7, 26, 8, 0, 0),
        "wr_window_at_end": _WINDOW_END,
        "wr_window_after": _WINDOW_END + timedelta(seconds=1),
    }
    async with db.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id=workflow_id,
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
                title="created_at window fixture",
                workflow_definition={},
                version=1,
            )
        )
        await session.flush()
        for workflow_run_id, created_at in created.items():
            session.add(
                _workflow_run_model(
                    workflow_run_id=f"{workflow_run_id}_{organization_id}",
                    queued_at=created_at,
                    workflow_id=workflow_id,
                    workflow_permanent_id=workflow_permanent_id,
                    organization_id=organization_id,
                    status=(
                        WorkflowRunStatus.failed.value
                        if workflow_run_id == "wr_window_inside_other"
                        else WorkflowRunStatus.completed.value
                    ),
                    webhook_callback_url=(
                        None
                        if workflow_run_id == "wr_window_inside_other"
                        else "https://hooks.example.test/window-term"
                    ),
                )
            )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_at_start", "created_at_end", "expected_run_ids"),
    [
        # Inclusive start, exclusive end, on the naive UTC column.
        (_WINDOW_START, _WINDOW_END, ["wr_window_inside_other", "wr_window_inside", "wr_window_at_start"]),
        (
            _WINDOW_START,
            None,
            [
                "wr_window_after",
                "wr_window_at_end",
                "wr_window_inside_other",
                "wr_window_inside",
                "wr_window_at_start",
            ],
        ),
        (None, _WINDOW_END, ["wr_window_inside_other", "wr_window_inside", "wr_window_at_start", "wr_window_before"]),
        # Aware bounds name the same instants in other offsets and must be normalized to naive UTC.
        (
            datetime(2026, 7, 20, 14, 0, 0, tzinfo=timezone(timedelta(hours=2))),
            datetime(2026, 7, 30, 7, 0, 0, tzinfo=timezone(timedelta(hours=-5))),
            ["wr_window_inside_other", "wr_window_inside", "wr_window_at_start"],
        ),
        (
            datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC),
            datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC),
            ["wr_window_inside_other", "wr_window_inside", "wr_window_at_start"],
        ),
    ],
)
async def test_get_workflow_runs_filters_by_explicit_created_at_bounds(
    org_scoped_db: tuple[AgentDB, AsyncEngine, str],
    created_at_start: datetime | None,
    created_at_end: datetime | None,
    expected_run_ids: list[str],
) -> None:
    db, _engine, organization_id = org_scoped_db
    await _seed_created_at_window_runs(db, organization_id)

    runs = await db.workflow_runs.get_workflow_runs(
        organization_id=organization_id,
        page_size=20,
        created_at_start=created_at_start,
        created_at_end=created_at_end,
    )

    assert _window_run_names(runs, organization_id) == expected_run_ids


@pytest.mark.asyncio
@pytest.mark.usefixtures("run_reader_search")
async def test_get_workflow_runs_never_defaults_a_window_and_combines_bounds_with_other_filters(
    org_scoped_db: tuple[AgentDB, AsyncEngine, str],
) -> None:
    db, _engine, organization_id = org_scoped_db
    await _seed_created_at_window_runs(db, organization_id)

    # The repository applies only the bounds it is given; the default window is the route's policy.
    unbounded = await db.workflow_runs.get_workflow_runs(
        organization_id=organization_id, page_size=20, search_key="window-term"
    )
    windowed_page = await db.workflow_runs.get_workflow_runs(
        organization_id=organization_id,
        page=2,
        page_size=1,
        status=[WorkflowRunStatus.completed],
        search_key="window-term",
        created_at_start=_WINDOW_START,
        created_at_end=_WINDOW_END,
    )
    other_org = await db.workflow_runs.get_workflow_runs(
        organization_id="o_someone_else", page_size=20, created_at_start=_WINDOW_START
    )

    assert set(_window_run_names(unbounded, organization_id)) == {
        "wr_window_before",
        "wr_window_at_start",
        "wr_window_inside",
        "wr_window_at_end",
        "wr_window_after",
    }
    assert _window_run_names(windowed_page, organization_id) == ["wr_window_at_start"]
    assert other_org == []


@pytest.mark.asyncio
async def test_get_workflow_runs_complete_id_search_still_applies_explicit_created_at_bounds(
    org_scoped_db: tuple[AgentDB, AsyncEngine, str],
) -> None:
    # The route lets a complete run or task id skip the default window, so the caller's bounds are all that narrow it.
    db, _engine, organization_id = org_scoped_db
    await _seed_created_at_window_runs(db, organization_id)
    run_id, task_id = generate_workflow_run_id(), generate_task_id()
    created_at = _WINDOW_START - timedelta(days=60)
    async with db.Session() as session:
        session.add(
            _workflow_run_model(
                workflow_run_id=run_id,
                queued_at=created_at,
                workflow_id=f"wf_window_{organization_id}",
                workflow_permanent_id=f"wpid_window_{organization_id}",
                organization_id=organization_id,
            )
        )
        await session.flush()
        session.add(
            TaskModel(task_id=task_id, organization_id=organization_id, workflow_run_id=run_id, status="completed")
        )
        await session.commit()

    for search_key in (run_id, task_id):
        before_window = await db.workflow_runs.get_workflow_runs(
            organization_id=organization_id, search_key=search_key, created_at_end=_WINDOW_START
        )
        in_window = await db.workflow_runs.get_workflow_runs(
            organization_id=organization_id, search_key=search_key, created_at_start=_WINDOW_START
        )
        assert [run.workflow_run_id for run in before_window] == [run_id], search_key
        assert in_window == [], search_key


@pytest.mark.asyncio
async def test_latest_finished_run_for_a_version_is_its_newest_final_top_level_run_since_the_start(
    sqlite_db: AgentDB,
) -> None:
    since = datetime(2026, 11, 12, 12, 0)
    rows = [
        ("wr_before_write", "wf_test", WorkflowRunStatus.completed, None, -1),
        ("wr_older", "wf_test", WorkflowRunStatus.completed, None, 1),
        ("wr_newest", "wf_test", WorkflowRunStatus.completed, None, 2),
        ("wr_child", "wf_test", WorkflowRunStatus.completed, "wr_newest", 3),
        ("wr_failed", "wf_test", WorkflowRunStatus.failed, None, 4),
        ("wr_test_copy", "wf_test_copy", WorkflowRunStatus.completed, None, 5),
        ("wr_running", "wf_test", WorkflowRunStatus.running, None, 7),
    ]
    async with sqlite_db.Session() as session:
        for run_id, workflow_id, status, parent, offset in rows:
            run = _workflow_run_model(
                workflow_run_id=run_id,
                queued_at=since + timedelta(minutes=offset),
                workflow_id=workflow_id,
                status=status.value,
            )
            run.parent_workflow_run_id = parent
            session.add(run)
        draft_test = _workflow_run_model(
            workflow_run_id="wr_draft_test",
            queued_at=since + timedelta(minutes=6),
            workflow_id="wf_draft",
            status=WorkflowRunStatus.completed.value,
        )
        draft_test.ember_session_id = "wcc_test"
        session.add(draft_test)
        await session.commit()

    run = await sqlite_db.workflow_runs.get_latest_finished_run_for_workflow_version(
        "org_test", "wpid_test", "wf_test", since
    )

    assert run is not None and run.workflow_run_id == "wr_failed"
    assert (
        await sqlite_db.workflow_runs.get_latest_finished_run_for_workflow_version(
            "org_test", "wpid_test", "wf_test", since + timedelta(minutes=5)
        )
        is None
    )
