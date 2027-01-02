"""Run minutes count compute, so a workflow run that never reached ``running``
must contribute no minutes (SKY-14608) -- but the exclusion itself is exported,
tagged ``excluded_reason="never_started"``, so the removed cohort stays
observable instead of silently vanishing.

Both terminal writers derive ``duration_seconds`` from
``COALESCE(started_at, created_at)``. On a run finalized straight out of the
queue that fallback measures queue age, and the run held no pod at all -- which
is why the emission, not the duration, is what carries the exclusion. The two
writers carry independent copies of the logic, so both are covered here.

The same rule governs the task_v1 emitter in ``Agent.update_task``, which reads
the task once on entry and finalizes it later: it is covered here too, because
only the post-claim row can say whether the task started.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from skyvern.forge import agent as agent_module
from skyvern.forge import app
from skyvern.forge.agent import ForgeAgent
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.experimentation.billing_tier import BillingTier
from skyvern.forge.sdk.models import StepStatus
from skyvern.forge.sdk.schemas.tasks import Task, TaskStatus
from skyvern.forge.sdk.workflow import service as service_module
from skyvern.forge.sdk.workflow.models.block import BlockType
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.run_enums import RunEngine, RunType
from skyvern.schemas.workflows import WorkflowStatus
from tests.unit.force_stub_app import make_workflow_run_attempts_fake
from tests.unit.helpers import make_step


def _make_row(*, started: bool) -> MagicMock:
    now = datetime.now(UTC)
    row = MagicMock()
    row.workflow_run_id = "wr_gate"
    row.workflow_id = "wf_gate"
    row.organization_id = "org_gate"
    row.parent_workflow_run_id = None
    row.created_at = now - timedelta(minutes=30)
    row.queued_at = None
    row.started_at = (now - timedelta(minutes=20)) if started else None
    row.status = WorkflowRunStatus.canceled
    row.run_with = None
    row.ai_fallback = False
    row.trigger_type = None
    row.workflow_schedule_id = None
    row.failure_category = None
    row.sequential_key = None
    row.depends_on_workflow_run_id = None
    row.sequential_credential_id = None
    row.reuse_bound_key = None
    return row


@pytest.fixture
def record_run_duration(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    emitter = AsyncMock()
    monkeypatch.setattr(app.AGENT_FUNCTION, "record_run_duration", emitter)
    monkeypatch.setattr(WorkflowService, "_apply_completion_run_tags_best_effort", AsyncMock())
    monkeypatch.setattr(WorkflowService, "_schedule_workflow_run_terminal_hooks", MagicMock())
    monkeypatch.setattr(WorkflowService, "_sync_task_run_from_workflow_run", AsyncMock())
    return emitter


def _assert_emission(record_run_duration: AsyncMock, *, started: bool) -> None:
    assert record_run_duration.await_count == 1
    kwargs = record_run_duration.await_args.kwargs
    if started:
        assert kwargs["excluded_reason"] is None
        assert kwargs["duration_seconds"] == pytest.approx(20 * 60, abs=5)
    else:
        # Excluded, not silent: the recorder turns this into a zero-minute sample
        # tagged excluded=never_started, so sums stay compute-only while the
        # exclusion stays countable.
        assert kwargs["excluded_reason"] == "never_started"


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_terminal_write_emits_minutes_only_for_runs_that_started(
    record_run_duration: AsyncMock,
    started: bool,
) -> None:
    await WorkflowService()._after_workflow_run_status_write(_make_row(started=started), WorkflowRunStatus.canceled)

    _assert_emission(record_run_duration, started=started)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_conditional_cancel_emits_minutes_only_for_runs_that_started(
    monkeypatch: pytest.MonkeyPatch,
    record_run_duration: AsyncMock,
    started: bool,
) -> None:
    row = _make_row(started=started)
    monkeypatch.setattr(
        app.DATABASE.workflow_runs,
        "update_workflow_run_if_not_final",
        AsyncMock(return_value=row),
    )

    await WorkflowService().mark_workflow_run_as_canceled_if_not_final(workflow_run_id="wr_gate")

    _assert_emission(record_run_duration, started=started)


@pytest.mark.asyncio
async def test_terminal_bookkeeping_survives_attempt_lookup_failure(
    monkeypatch: pytest.MonkeyPatch, record_run_duration: AsyncMock
) -> None:
    row = _make_row(started=True)
    monkeypatch.setattr(app.DATABASE.workflow_runs, "update_workflow_run_if_not_final", AsyncMock(return_value=row))
    monkeypatch.setattr(service_module, "on_terminal_transition", AsyncMock())
    attempts = make_workflow_run_attempts_fake()
    attempts.get_attempts = AsyncMock(side_effect=RuntimeError("read unavailable"))
    monkeypatch.setattr(app.DATABASE, "workflow_run_attempts", attempts)
    service = WorkflowService()
    sync_task_run = AsyncMock()
    monkeypatch.setattr(service, "_sync_task_run_from_workflow_run", sync_task_run)
    terminal_hooks = MagicMock()
    monkeypatch.setattr(service, "_schedule_workflow_run_terminal_hooks", terminal_hooks)

    await service._update_workflow_run_status(workflow_run_id="wr_gate", status=WorkflowRunStatus.canceled)
    # The set is shared across service instances; only this loop's task is ours to drain.
    loop = asyncio.get_running_loop()
    await asyncio.gather(*[task for task in service._background_tasks if task.get_loop() is loop])

    _assert_emission(record_run_duration, started=True)
    sync_task_run.assert_awaited_once()
    # Enrolment is unknown, so the no-policy terminal hooks are not fired for a possibly enrolled run.
    terminal_hooks.assert_not_called()


def _make_task(*, status: TaskStatus, started_at: datetime | None, finished_at: datetime | None = None) -> Task:
    now = datetime.now(UTC)
    return Task(
        task_id="tsk_gate",
        organization_id="org_gate",
        url="https://example.com",
        status=status,
        created_at=now - timedelta(minutes=30),
        modified_at=now,
        started_at=started_at,
        finished_at=finished_at,
        workflow_run_id=None,
    )


@pytest.mark.asyncio
async def test_task_v1_emission_reads_started_at_from_the_claim_not_the_entry_read(
    monkeypatch: pytest.MonkeyPatch,
    record_run_duration: AsyncMock,
) -> None:
    """A worker can stamp ``started_at`` between ``update_task``'s entry read and its
    finished_at claim. Deciding the exclusion off the entry read would bill that
    task's real compute as ``never_started`` and emit zero minutes for it.
    """
    now = datetime.now(UTC)
    entry_task = _make_task(status=TaskStatus.queued, started_at=None)
    claimed_task = _make_task(
        status=TaskStatus.canceled,
        started_at=now - timedelta(minutes=9),
        finished_at=now,
    )
    monkeypatch.setattr(app.DATABASE.tasks, "get_task", AsyncMock(return_value=entry_task))
    monkeypatch.setattr(
        app.DATABASE.tasks,
        "update_task_and_claim_finish_for_cancel",
        AsyncMock(return_value=(claimed_task, True, True)),
    )
    monkeypatch.setattr(agent_module, "save_task_logs", AsyncMock())

    await ForgeAgent().update_task(entry_task, status=TaskStatus.canceled)

    assert record_run_duration.await_count == 1
    kwargs = record_run_duration.await_args.kwargs
    assert kwargs.get("excluded_reason") is None
    assert kwargs["duration_seconds"] == pytest.approx(9 * 60, abs=5)


@pytest.mark.asyncio
async def test_task_v1_cancel_callback_uses_status_transition_not_finish_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    entry_task = _make_task(status=TaskStatus.running, started_at=now - timedelta(minutes=5), finished_at=now)
    canceled_task = _make_task(status=TaskStatus.canceled, started_at=entry_task.started_at, finished_at=now)
    cancel_update = AsyncMock(return_value=(canceled_task, False, True))
    callback = AsyncMock()
    monkeypatch.setattr(app.DATABASE.tasks, "get_task", AsyncMock(return_value=entry_task))
    monkeypatch.setattr(app.DATABASE.tasks, "update_task_and_claim_finish_for_cancel", cancel_update)
    monkeypatch.setattr(agent_module, "save_task_logs", AsyncMock())

    result, status_changed = await ForgeAgent().update_task_for_cancel(
        entry_task,
        audit_actor=SimpleNamespace(),
        on_transition=callback,
    )

    assert result is canceled_task
    assert status_changed is True
    callback.assert_awaited_once()


FINALLY_BLOCK_SECONDS = 5 * 60
BODY_SECONDS = 20 * 60


class _Clock:
    """The service reads wall clock through ``service_module.datetime``. Driving it by hand is
    what makes the body's minutes and the finally block's minutes two distinct intervals
    rather than two reads of the same instant."""

    def __init__(self, start: datetime) -> None:
        self.now_value = start

    def advance(self, seconds: float) -> None:
        self.now_value += timedelta(seconds=seconds)

    def now(self, tz: tzinfo | None = None) -> datetime:
        return self.now_value if tz is None else self.now_value.astimezone(tz)


class _FakeWorkflowRunStore:
    """The two writers ``_update_workflow_run_status`` picks between, over one mutable row: a
    conditional claim that refuses an already-terminal row, and the unconditional overwrite.
    A terminal write stamps ``finished_at`` at the clock's current instant, as the real row does.
    """

    def __init__(self, row: SimpleNamespace, clock: _Clock) -> None:
        self.row = row
        self.clock = clock

    def snapshot(self) -> SimpleNamespace:
        return copy.copy(self.row)

    async def get_workflow_run(self, workflow_run_id: str, organization_id: str | None = None) -> SimpleNamespace:
        return self.snapshot()

    async def update_workflow_run_if_not_final(
        self, workflow_run_id: str, status: WorkflowRunStatus, **_: object
    ) -> SimpleNamespace | None:
        if self.row.status.is_final():
            return None
        self.row.status = status
        if status.is_final():
            self.row.finished_at = self.clock.now_value
        return self.snapshot()

    async def update_workflow_run(
        self, workflow_run_id: str, status: WorkflowRunStatus | None = None, **_: object
    ) -> SimpleNamespace:
        if status is not None:
            self.row.status = status
        return self.snapshot()


@pytest.mark.asyncio
async def test_finally_block_re_finalization_records_only_the_minutes_it_added(
    monkeypatch: pytest.MonkeyPatch,
    record_run_duration: AsyncMock,
) -> None:
    """A run whose body terminalized it and whose workflow declares a finally block is written
    back to ``running`` so the block can execute, then terminalized again. Both writes flip a
    non-terminal row to a terminal one, so recording each one's full ``now - started_at``
    bills the body twice (SKY-14606). The second write owes only the compute the first did
    not measure -- and it does owe that, because the finally block is real work on the pod.
    """
    clock = _Clock(datetime.now(UTC))
    started_at = clock.now_value
    store = _FakeWorkflowRunStore(
        SimpleNamespace(
            workflow_run_id="wr_finally",
            workflow_id="wf_finally",
            browser_settings=None,
            workflow_permanent_id="wpid_finally",
            organization_id="org_finally",
            parent_workflow_run_id=None,
            status=WorkflowRunStatus.running,
            failure_reason=None,
            failure_category=None,
            created_at=started_at,
            queued_at=None,
            started_at=started_at,
            finished_at=None,
            run_with="agent",
            ai_fallback=False,
            trigger_type=None,
            workflow_schedule_id=None,
            sequential_key=None,
            depends_on_workflow_run_id=None,
            sequential_credential_id=None,
            task_queue=None,
            browser_session_id=None,
            browser_profile_id=None,
            browser_seed_source=None,
            browser_sink_profile_id=None,
            debug_session_id=None,
            copilot_session_id=None,
            browser_address=None,
            start_fresh_browser=None,
            reuse_browser_session=None,
            reuse_bound_key=None,
            ignore_inherited_workflow_system_prompt=False,
            proxy_location=None,
            max_elapsed_time_minutes=None,
            code_gen=False,
        ),
        clock,
    )
    workflow = SimpleNamespace(
        workflow_id="wf_finally",
        workflow_permanent_id="wpid_finally",
        organization_id="org_finally",
        status=WorkflowStatus.published,
        title="Finally workflow",
        persist_browser_session=False,
        reuse_browser_session=False,
        generate_script_on_terminal=False,
        model=None,
        workflow_definition=SimpleNamespace(
            parameters=[],
            finally_block_label="cleanup",
            blocks=[SimpleNamespace(block_type=BlockType.TASK)],
        ),
    )
    organization = SimpleNamespace(organization_id="org_finally")

    monkeypatch.setattr(service_module, "datetime", SimpleNamespace(now=clock.now))
    monkeypatch.setattr(
        service_module.app,
        "WORKFLOW_CONTEXT_MANAGER",
        SimpleNamespace(
            initialize_workflow_run_context=AsyncMock(),
            get_workflow_run_context=lambda _workflow_run_id: SimpleNamespace(browser_session_id=None),
        ),
    )
    monkeypatch.setattr(
        service_module.app,
        "DATABASE",
        SimpleNamespace(workflow_runs=store, workflow_run_attempts=make_workflow_run_attempts_fake()),
    )
    monkeypatch.setattr(service_module.workflow_script_service, "workflow_has_conditionals", lambda _workflow: False)
    monkeypatch.setattr(
        service_module.workflow_script_service,
        "get_workflow_script",
        AsyncMock(return_value=(None, None, False)),
    )
    monkeypatch.setattr(service_module.skyvern_context, "current", lambda: None)
    monkeypatch.setattr(service_module, "is_adaptive_caching", lambda _workflow, _workflow_run: False)
    monkeypatch.setattr(service_module, "_get_workflow_run_max_elapsed_timeout_seconds", lambda _workflow_run: 10.0)

    svc = WorkflowService()

    async def terminalize_inside_body(**_: object) -> tuple[SimpleNamespace, set[str]]:
        clock.advance(BODY_SECONDS)
        await svc.mark_workflow_run_as_terminated(
            workflow_run_id="wr_finally",
            failure_reason="terminate criterion matched",
        )
        return store.snapshot(), set()

    statuses_seen_by_finally_block: list[WorkflowRunStatus] = []

    async def observe_finally_block(**_: object) -> None:
        statuses_seen_by_finally_block.append(store.row.status)
        clock.advance(FINALLY_BLOCK_SECONDS)
        return None

    monkeypatch.setattr(svc, "get_workflow_run", AsyncMock(side_effect=lambda **_: store.snapshot()))
    monkeypatch.setattr(svc, "get_workflow_by_workflow_run_id", AsyncMock(return_value=workflow))
    monkeypatch.setattr(svc, "bind_browser_action_policy", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "mark_workflow_run_as_running", AsyncMock(side_effect=lambda **_: store.snapshot()))
    monkeypatch.setattr(svc, "get_workflow_run_parameter_tuples", AsyncMock(return_value=[]))
    monkeypatch.setattr(svc, "get_workflow_output_parameters", AsyncMock(return_value=[]))
    monkeypatch.setattr(svc, "_collect_inherited_workflow_system_prompt", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "auto_create_browser_session_if_needed", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "_get_run_browser_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "_execute_workflow_blocks", AsyncMock(side_effect=terminalize_inside_body))
    monkeypatch.setattr(svc, "generate_script_if_needed", AsyncMock())
    monkeypatch.setattr(svc, "should_run_script", AsyncMock(return_value=False))
    monkeypatch.setattr(svc, "_execute_finally_block_if_configured", AsyncMock(side_effect=observe_finally_block))
    monkeypatch.setattr(svc, "clean_up_workflow", AsyncMock())

    await svc.execute_workflow(workflow_run_id="wr_finally", api_key=None, organization=organization)

    # The row really was re-opened and re-finalized. Without both flips there is nothing to
    # double-count and the durations below would pass for the wrong reason.
    assert statuses_seen_by_finally_block == [WorkflowRunStatus.running]
    assert store.row.status == WorkflowRunStatus.terminated

    # Two terminal writes, two samples: dropping the second would erase the finally block's
    # own compute, which is as wrong as counting the body twice.
    assert record_run_duration.await_count == 2
    body_call, re_finalize_call = record_run_duration.await_args_list
    assert [call.kwargs["status"] for call in (body_call, re_finalize_call)] == [str(WorkflowRunStatus.terminated)] * 2
    assert body_call.kwargs["excluded_reason"] is None
    assert body_call.kwargs["duration_seconds"] == pytest.approx(BODY_SECONDS)
    assert re_finalize_call.kwargs["duration_seconds"] == pytest.approx(FINALLY_BLOCK_SECONDS)

    # The invariant the delta form exists to hold: the samples partition the run's wall clock
    # rather than overlapping on the body.
    wall_clock_seconds = (clock.now_value - started_at).total_seconds()
    assert wall_clock_seconds == pytest.approx(BODY_SECONDS + FINALLY_BLOCK_SECONDS)
    assert sum(call.kwargs["duration_seconds"] for call in record_run_duration.await_args_list) == pytest.approx(
        wall_clock_seconds
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_type", "engine", "model"),
    [
        (RunType.task_v1, RunEngine.skyvern_v1, "known-model"),
        (RunType.openai_cua, RunEngine.openai_cua, "known-model"),
        (RunType.anthropic_cua, RunEngine.anthropic_cua, "known-model"),
        (RunType.ui_tars, RunEngine.ui_tars, "known-model"),
        (RunType.openai_cua, RunEngine.openai_cua, None),
        (RunType.task_v3, RunEngine.skyvern_v1, "known-model"),
    ],
)
async def test_duration_metrics_log_carries_task_run_type_for_a_bare_task(
    monkeypatch: pytest.MonkeyPatch,
    record_run_duration: AsyncMock,
    run_type: RunType,
    engine: RunEngine,
    model: str | None,
) -> None:
    now = datetime.now(UTC)
    entry_task = _make_task(status=TaskStatus.running, started_at=now - timedelta(minutes=5))
    claimed_task = _make_task(status=TaskStatus.completed, started_at=now - timedelta(minutes=5), finished_at=now)
    monkeypatch.setattr(app.DATABASE.tasks, "get_task", AsyncMock(return_value=entry_task))
    monkeypatch.setattr(
        app.DATABASE.tasks, "update_task_and_claim_finish", AsyncMock(return_value=(claimed_task, True))
    )
    monkeypatch.setattr(app.DATABASE.tasks, "get_run", AsyncMock(return_value=MagicMock(task_run_type=run_type)))
    monkeypatch.setattr(agent_module, "save_task_logs", AsyncMock())
    monkeypatch.setattr(agent_module, "save_step_logs", AsyncMock())
    step = make_step(now, entry_task, step_id="step_duration", status=StepStatus.running, order=0, output=None)
    step.last_llm_model = model
    monkeypatch.setattr(app.DATABASE.tasks, "get_step", AsyncMock(side_effect=AssertionError("unexpected step read")))
    monkeypatch.setattr(app.DATABASE.tasks, "update_step", AsyncMock(return_value=step))
    context = SkyvernContext(task_id=entry_task.task_id, engine=engine)

    with skyvern_context.scoped(context), capture_logs() as logs:
        await ForgeAgent().update_task(entry_task, status=TaskStatus.completed)
        await ForgeAgent().update_step(step, status=StepStatus.failed)

    duration_logs = [e for e in logs if e.get("event") == "Task duration metrics"]
    assert len(duration_logs) == 1
    assert duration_logs[0]["task_run_type"] == run_type.value
    assert duration_logs[0]["engine"] == engine.value
    step_logs = [e for e in logs if e.get("event") == "Step duration metrics"]
    assert len(step_logs) == 1
    assert step_logs[0]["engine"] == engine.value
    assert step_logs[0]["model"] == model


@pytest.fixture
def scoped_context() -> Iterator[SkyvernContext]:
    context = SkyvernContext()
    skyvern_context.set(context)
    try:
        yield context
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
async def test_duration_log_survives_a_failed_arm_lookup(
    monkeypatch: pytest.MonkeyPatch,
    record_run_duration: AsyncMock,
) -> None:
    # The arm read is best-effort telemetry: a lookup failure must neither drop the log nor
    # break run finalization (SKY-15561, mirrors SKY-15499's task_run_type discipline).
    from structlog.testing import capture_logs

    monkeypatch.setattr(
        service_module,
        "resolved_workflow_block_engine_arm_attribution",
        MagicMock(side_effect=RuntimeError("context lookup blew up")),
    )

    with capture_logs() as logs:
        await WorkflowService()._after_workflow_run_status_write(_make_row(started=True), WorkflowRunStatus.canceled)

    duration_logs = [e for e in logs if e.get("event") == "Workflow run duration metrics"]
    assert len(duration_logs) == 1
    assert duration_logs[0]["task_v3_ab_arm"] == "unknown"
    # A tier that could not be read reports "unknown" too, never a tier nobody observed (SKY-16122).
    assert duration_logs[0]["billing_tier"] == BillingTier.UNKNOWN
    assert record_run_duration.await_count == 1
