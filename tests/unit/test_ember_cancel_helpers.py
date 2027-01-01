"""Tests for the copilot orphan-workflow cancellation helpers.

Covers:
- A run that has ended keeps its task until its cleanup and webhook are done; a
  run that may still act is cancelled.
- ``_trusted_post_drain_status`` accepts post-drain rows that landed in a
  non-ambiguous terminal state (``completed``/``failed``/``terminated``/
  ``timed_out``) and rejects ``canceled``. At post-drain read time a
  ``canceled`` row can't be told apart from the synthetic ``canceled`` that
  ``mark_workflow_run_as_canceled_if_not_final`` writes as a last-resort
  fallback; callsites that want the legitimate-``canceled`` signal read the
  row BEFORE invoking the cancel helper.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from skyvern.forge import app as forge_app
from skyvern.forge.sdk.ember import runtime
from skyvern.forge.sdk.ember.agent_context import AttachedBrowserDriver
from skyvern.forge.sdk.ember.browser_target import BROWSER_TARGET_PARAM_NAME, resolve_browser_session_binding
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.runtime import browser_session_lock
from skyvern.forge.sdk.ember.tools import _cancel_run_task_if_not_final, _trusted_post_drain_status, run_execution
from skyvern.forge.sdk.ember.tools.run_execution import _run_blocks_and_collect_debug
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from tests.unit.ember_test_helpers import (
    HANDBACK_WORKFLOW_YAML,
    OWNED_RUN_ID,
    SEARCH_THEN_SELECT_WORKFLOW_YAML,
    OwnedRunRow,
    adopted_detached_tasks,
    install_fresh_run_browser,
    install_run_blocks_harness,
    install_secret_carrying_run_registry,
    make_build_test_ctx,
    make_ember_ctx,
    refuse_seeded_origin_output_once,
    settle_cancelled_tools,
    stamping_browser_manager,
    stop_activity_renewer,
    terminal_extraction_block,
)


class _FakeService:
    def __init__(self) -> None:
        self.mark_calls: list[str] = []
        self.raise_on_mark: Exception | None = None

    async def mark_workflow_run_as_canceled_if_not_final(
        self,
        workflow_run_id: str,
    ) -> Any:
        self.mark_calls.append(workflow_run_id)
        if self.raise_on_mark is not None:
            raise self.raise_on_mark
        return None


@pytest.mark.asyncio
async def test_cancel_helper_does_not_raise_on_mark_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Secondary errors during cleanup are logged, not propagated — otherwise
    they would replace the original timeout/cancellation surface."""
    from skyvern.forge import app as forge_app

    service = _FakeService()
    service.raise_on_mark = RuntimeError("DB is down")
    monkeypatch.setattr(forge_app, "WORKFLOW_SERVICE", service)
    monkeypatch.setattr(run_execution, "_safe_read_workflow_run", AsyncMock(return_value=None))

    async def long_running() -> None:
        await asyncio.sleep(60)

    run_task = asyncio.create_task(long_running())

    # Must not raise despite the mark raising.
    await _cancel_run_task_if_not_final(run_task, "wr_2", "org-1", None)
    assert run_task.cancelled()


# ---------------------------------------------------------------------------
# _trusted_post_drain_status
# ---------------------------------------------------------------------------
#
# After the poll loop exhausts its budget, ``_cancel_run_task_if_not_final``
# waits briefly for ``execute_workflow``'s shielded finalize, then writes
# synthetic ``canceled`` as a last-resort fallback when nothing else finalized
# the row. At post-drain read time a row with status ``canceled`` could be
# either that synthetic fallback or a legitimate cancel that the drain
# restored — the two are indistinguishable on disk. ``_trusted_post_drain_status``
# therefore only accepts the unambiguous terminal statuses; the callsite
# reads the row BEFORE the cancel helper runs to catch any legitimate
# ``canceled`` self-finalize.


def _run_with_status(status: str) -> SimpleNamespace:
    return SimpleNamespace(status=status)


@pytest.mark.parametrize(
    "status",
    [
        WorkflowRunStatus.completed.value,
        WorkflowRunStatus.failed.value,
        WorkflowRunStatus.terminated.value,
        WorkflowRunStatus.timed_out.value,
    ],
)
def test_trusted_post_drain_accepts_real_terminal_statuses(status: str) -> None:
    """Statuses reachable via ``_finalize_workflow_run_status`` — the drain's
    real finalize step — let the tool fall through into the normal result
    path so ``run_ok`` / ``failure_reason`` land correctly for the LLM."""
    run = _run_with_status(status)
    assert _trusted_post_drain_status(run) == status


def test_trusted_post_drain_rejects_canceled() -> None:
    """``canceled`` at post-drain read time is ambiguous: it could be the
    synthetic fallback that ``mark_workflow_run_as_canceled_if_not_final``
    writes when the run was genuinely stuck, OR a legitimate cancel that
    ``_finalize_workflow_run_status`` restored. The helper rejects both; the
    callsite handles the legitimate case with a pre-cancel read instead."""
    run = _run_with_status(WorkflowRunStatus.canceled.value)
    assert _trusted_post_drain_status(run) is None


@pytest.mark.parametrize(
    "status",
    [
        WorkflowRunStatus.created.value,
        WorkflowRunStatus.queued.value,
        WorkflowRunStatus.running.value,
        WorkflowRunStatus.paused.value,
    ],
)
def test_trusted_post_drain_rejects_non_final_statuses(status: str) -> None:
    """A non-final post-drain status means the drain did not manage to
    reconcile the row within its grace window. Emit the timeout error."""
    run = _run_with_status(status)
    assert _trusted_post_drain_status(run) is None


async def _build_test_under_backstop(
    ctx: EmberContext, fire_when: asyncio.Event, block_labels: tuple[str, ...] = ("extract_heading",), **run: Any
) -> None:
    """Expire the stream's real timeout once the tool reaches the phase under test, not after a wall-clock delay."""
    async with asyncio.timeout(None) as deadline:
        ctx.model_stream_deadline = deadline

        async def _expire_when_reached() -> None:
            await fire_when.wait()
            deadline.reschedule(asyncio.get_running_loop().time())

        trigger = asyncio.create_task(_expire_when_reached())
        try:
            await _run_blocks_and_collect_debug({"block_labels": list(block_labels), "parameters": {}}, ctx, **run)
        finally:
            trigger.cancel()


class _InlineRun:
    """An inline test run whose ``script`` moves the shared row, takes page actions, and sends its webhook last."""

    def __init__(self, owned: OwnedRunRow, script: Callable[[_InlineRun], Awaitable[None]]) -> None:
        self.owned = owned
        self.row = owned.row
        self.actions = 0
        self.webhook_result: str | None = None
        self.reached = asyncio.Event()
        self.receiver_answers = asyncio.Event()
        self.task: asyncio.Task[Any] | None = None

        async def _execute(**_kwargs: object) -> None:
            self.task = asyncio.current_task()
            await script(self)

        forge_app.WORKFLOW_SERVICE.execute_workflow = _execute

    async def act(self, times: int) -> None:
        for _ in range(times):
            self.actions += 1
            await asyncio.sleep(0.001)

    async def clean_up_and_send_webhook(self) -> None:
        self.reached.set()
        await self.receiver_answers.wait()
        self.webhook_result = "delivered"


async def _inline_run(
    monkeypatch: pytest.MonkeyPatch,
    script: Callable[[_InlineRun], Awaitable[None]],
    *,
    any_outcome_block: bool = False,
    poll_seconds: float = 0,
) -> tuple[_InlineRun, asyncio.Task[Any]]:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running"
    )
    monkeypatch.setattr(run_execution, "RUN_BLOCKS_POLL_INTERVAL_SECONDS", poll_seconds)
    if any_outcome_block:
        definition = harness["workflow"].workflow_definition
        definition.finally_block_label = definition.blocks[-1].label
    run = _InlineRun(OwnedRunRow(monkeypatch), script)
    ctx = make_build_test_ctx(harness, monkeypatch)
    tool = asyncio.create_task(
        _run_blocks_and_collect_debug({"block_labels": ["extract_heading"], "parameters": {}}, ctx)
    )
    return run, tool


async def _stop(monkeypatch: pytest.MonkeyPatch, tool: asyncio.Task[Any], *, twice: bool) -> None:
    """Cancel the tool; ``twice`` lands the second cancel while the first one still reads the run's status."""
    if not twice:
        tool.cancel()
        return
    reading, release = asyncio.Event(), asyncio.Event()
    read = run_execution._safe_read_workflow_run

    async def _slow_read(*args: Any, **kwargs: Any) -> Any:
        reading.set()
        await release.wait()
        return await read(*args, **kwargs)

    monkeypatch.setattr(run_execution, "_safe_read_workflow_run", _slow_read)
    tool.cancel()
    await reading.wait()
    tool.cancel()
    await _settled(tool)
    release.set()
    await settle_cancelled_tools()


async def _settled(task: asyncio.Task[Any]) -> None:
    await asyncio.wait_for(asyncio.wait((task,)), timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["poll", "stop", "stop_twice"])
@pytest.mark.parametrize("status", ["completed", "failed", "timed_out"])
async def test_a_run_that_ended_still_delivers_its_webhook(
    monkeypatch: pytest.MonkeyPatch, status: str, ended_by: str
) -> None:
    """Bug: cancelling the run's task once its row is final, which drops the webhook and the rest of cleanup."""

    async def _script(run: _InlineRun) -> None:
        run.row.status = WorkflowRunStatus(status)
        await run.clean_up_and_send_webhook()

    # A long interval makes Stop land before any poll has seen the final row.
    run, tool = await _inline_run(monkeypatch, _script, poll_seconds=0 if ended_by == "poll" else 60)
    if ended_by != "poll":
        await run.reached.wait()
        await _stop(monkeypatch, tool, twice=ended_by == "stop_twice")
    await _settled(tool)
    assert run.webhook_result is None and not run.task.done()

    run.receiver_answers.set()
    await _settled(run.task)
    assert run.webhook_result == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["stop_while_running", "stop_twice", "canceled_elsewhere", "stop_before_any_outcome_block"]
)
async def test_a_run_that_may_still_act_takes_no_action_after_it_is_stopped(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Bug: treating any final row as finished work, which leaves a stopped run driving the website."""

    async def _script(run: _InlineRun) -> None:
        run.row.status = WorkflowRunStatus.failed if case == "stop_before_any_outcome_block" else run.row.status
        run.reached.set()
        await run.act(10_000)

    run, tool = await _inline_run(
        monkeypatch,
        _script,
        any_outcome_block=case == "stop_before_any_outcome_block",
        poll_seconds=0 if case == "canceled_elsewhere" else 60,
    )
    await run.reached.wait()
    if case == "canceled_elsewhere":
        run.row.status = WorkflowRunStatus.canceled
    else:
        await _stop(monkeypatch, tool, twice=case == "stop_twice")
    await _settled(tool)
    await _settled(run.task)
    actions = run.actions
    await asyncio.sleep(0.05)

    assert run.task.cancelled() and run.actions == actions < 10_000


@pytest.mark.asyncio
async def test_a_failed_run_finishes_its_any_outcome_block_before_the_test_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug: trusting the moment a failed run is final before its any-outcome block sets it running again."""

    async def _script(run: _InlineRun) -> None:
        run.row.status = WorkflowRunStatus.failed
        for _ in range(4):
            run.owned.polled.clear()
            await run.owned.polled.wait()
        run.row.status = WorkflowRunStatus.running
        await run.act(20)
        ended_rows = AsyncMock(return_value=[terminal_extraction_block("completed")])
        forge_app.DATABASE.observer.get_workflow_run_blocks = ended_rows
        run.row.status = WorkflowRunStatus.failed
        await run.clean_up_and_send_webhook()

    run, tool = await _inline_run(monkeypatch, _script, any_outcome_block=True)
    await _settled(tool)
    assert run.actions == 20
    run.receiver_answers.set()
    await _settled(run.task)
    assert run.webhook_result == "delivered"


@pytest.mark.asyncio
async def test_a_finished_runs_cleanup_that_never_ends_is_cancelled_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug: no cap on the kept task, so a hung cleanup holds its browser session for the life of the server."""
    monkeypatch.setattr(run_execution, "_FINISHED_RUN_CLEANUP_CAP_SECONDS", 0.05)

    async def _script(run: _InlineRun) -> None:
        run.row.status = WorkflowRunStatus.completed
        await run.clean_up_and_send_webhook()

    run, tool = await _inline_run(monkeypatch, _script)
    await _settled(tool)
    assert not run.task.done()
    await _settled(run.task)
    assert run.task.cancelled() and run.webhook_result is None


@pytest.mark.asyncio
async def test_a_finished_sibling_does_not_unmark_a_concurrent_leavable_run() -> None:
    ctx = make_ember_ctx()
    ctx.budget_expiry_state.leavable_run_ids.extend(["wr_left", "wr_sibling"])
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0) as deadline:
            await asyncio.sleep(1)

    run_execution._unmark_leavable_run(ctx, "wr_sibling")

    assert run_execution._backstop_may_leave_run_running(deadline, ctx.budget_expiry_state, "wr_left")
    assert not run_execution._backstop_may_leave_run_running(deadline, ctx.budget_expiry_state, "wr_sibling")


@pytest.mark.asyncio
@pytest.mark.parametrize("block_first_read", [False, True])
async def test_backstop_detaches_an_inline_build_test_instead_of_cancelling_it(
    monkeypatch: pytest.MonkeyPatch, block_first_read: bool
) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running"
    )
    owned = OwnedRunRow(monkeypatch, block_first_read=block_first_read)
    ctx = make_build_test_ctx(harness, monkeypatch)
    ctx.minted_browser_sessions["pbs_run"] = None
    before = set(run_execution._DETACHED_CLEANUP_TASKS)

    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(ctx, fire_when=owned.polled)
    await settle_cancelled_tools()

    adopted = adopted_detached_tasks(before)
    try:
        assert owned.polled.is_set()
        assert owned.cancel_writes == []
        assert harness["executor_cancelled"] is False
        assert len(adopted) == 1 and not adopted[0].done()
        assert ctx.minted_browser_sessions == {"pbs_run": OWNED_RUN_ID}
        harness["clear"].assert_not_awaited()
    finally:
        for task in adopted:
            task.cancel()
        await asyncio.gather(*adopted, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["detached", "detached_owes_secrets", "on_chat_browser"])
async def test_backstop_during_submission_cancels_the_run(monkeypatch: pytest.MonkeyPatch, run: str) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running", dispatch_to_worker=True
    )
    owned = OwnedRunRow(monkeypatch)
    owned.row.status = WorkflowRunStatus.queued
    if run == "detached_owes_secrets":
        install_secret_carrying_run_registry(monkeypatch)
    submitted = asyncio.Event()

    async def _submit_forever(**_kwargs: object) -> None:
        submitted.set()
        await asyncio.Event().wait()

    harness["worker_execute"].side_effect = _submit_forever
    ctx = make_build_test_ctx(harness, monkeypatch, on_chat_browser=run == "on_chat_browser")

    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(ctx, fire_when=submitted)

    assert submitted.is_set()
    assert owned.draft_deletes.await_count == 1
    assert owned.cancel_writes == [OWNED_RUN_ID]
    if run == "detached_owes_secrets":
        assert not browser_session_lock(ctx, session_id="pbs_run").locked()
        assert ("pbs_run", OWNED_RUN_ID) in ctx.awaited_run_secret_handoffs


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["worker", "watchdog", "watchdog_cancel_in_flight"])
async def test_backstop_after_the_run_ended_does_not_leave_it_to_an_owner(
    monkeypatch: pytest.MonkeyPatch, ended_by: str
) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running", dispatch_to_worker=True
    )
    owned = OwnedRunRow(monkeypatch, block_first_cancel=ended_by == "watchdog_cancel_in_flight")
    if ended_by == "worker":
        owned.finish("completed")
    else:
        monkeypatch.setattr(run_execution, "time", SimpleNamespace(monotonic=itertools.count(step=600).__next__))
    run_ended = asyncio.Event()

    async def _park_after_the_run(*_args: object, **_kwargs: object) -> None:
        run_ended.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(run_execution, "_halt_turn_if_superseded", _park_after_the_run)
    ctx = make_build_test_ctx(harness, monkeypatch)

    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(
            ctx, fire_when=owned.cancel_started if ended_by == "watchdog_cancel_in_flight" else run_ended
        )

    assert owned.cancel_writes == ([] if ended_by == "worker" else [OWNED_RUN_ID])
    assert owned.row.status == ("completed" if ended_by == "worker" else "canceled")
    owned.draft_deletes.assert_awaited_once()
    harness["clear"].assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id", [None, OWNED_RUN_ID])
async def test_a_minted_browser_closes_at_turn_end_when_no_run_owns_it(
    monkeypatch: pytest.MonkeyPatch, run_id: str | None
) -> None:
    """A minted browser with no outstanding run closes at the turn boundary (SKY-18904)."""
    from skyvern.forge import app as forge_app

    monkeypatch.setattr(
        forge_app.PERSISTENT_SESSIONS_MANAGER,
        "get_session",
        AsyncMock(return_value=SimpleNamespace(runnable_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE,
        "workflow_runs",
        SimpleNamespace(
            get_workflow_run=AsyncMock(return_value=SimpleNamespace(status=WorkflowRunStatus.completed)),
            get_workflow_runs_by_parent_workflow_run_id=AsyncMock(return_value=[]),
        ),
    )
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(run_execution, "close_browser_session_quietly", close)

    ctx = make_ember_ctx()
    ctx.minted_browser_sessions["pbs_minted"] = run_id

    await run_execution.close_minted_browser_sessions(ctx)

    assert ctx.minted_browser_sessions == {}
    close.assert_awaited_once_with(ctx.organization_id, "pbs_minted", reason=BrowserSessionCloseReason.turn_ended)


def _ledger_with_superseded_browser(ctx: EmberContext, run_browser_run_id: str | None = "wr_resumed") -> None:
    ctx.minted_browser_sessions.update(
        {"pbs_run": run_browser_run_id, "pbs_old": "wr_old", "pbs_sibling": None, "pbs_chat": "wr_on_chat"}
    )
    ctx.last_run_blocks_browser_session_id = "pbs_old"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_lets_go_by", ["failing", "submitting"])
async def test_a_browser_two_calls_resume_survives_a_supersede_after_one_lets_go(first_lets_go_by: str) -> None:
    ctx = make_ember_ctx()
    ctx.minted_browser_sessions.update({"pbs_resumed": "wr_prev", "pbs_new": "wr_new"})
    first: set[str] = set()
    second: set[str] = set()
    run_execution._claim_minted_browser(ctx, "pbs_resumed", first)
    run_execution._claim_minted_browser(ctx, "pbs_resumed", second)

    if first_lets_go_by == "submitting":
        ctx.minted_browser_sessions["pbs_resumed"] = "wr_first"
        run_execution._release_minted_browser_claim(ctx, first, restore=False)
    else:
        run_execution._release_minted_browser_claim(ctx, first)
    third: set[str] = set()
    run_execution._claim_minted_browser(ctx, "pbs_resumed", third)
    run_execution._release_minted_browser_claim(ctx, second)
    run_execution.start_superseded_minted_browser_close(ctx, "pbs_new", None)
    assert "pbs_resumed" in ctx.minted_browser_sessions
    assert not ctx.superseded_minted_browser_sessions

    run_execution._release_minted_browser_claim(ctx, third)
    expected = "wr_first" if first_lets_go_by == "submitting" else "wr_prev"
    assert ctx.minted_browser_sessions["pbs_resumed"] == expected
    assert not ctx.minted_browser_claims


@pytest.mark.asyncio
@pytest.mark.parametrize("run_browser", ["resumed", "fresh"])
@pytest.mark.parametrize(
    "old_browser",
    ["idle", "run_still_live", "browser_call_in_flight", "browser_call_once_run_idle", "browser_operation_unwinding"],
)
async def test_a_submitted_test_closes_only_the_browsers_it_superseded(
    monkeypatch: pytest.MonkeyPatch, old_browser: str, run_browser: str
) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running"
    )
    owned = OwnedRunRow(monkeypatch)
    run_live_at_first = old_browser in ("run_still_live", "browser_call_once_run_idle")
    liveness_calls = 0

    async def _liveness(*_args: object) -> bool:
        nonlocal liveness_calls
        liveness_calls += 1
        if old_browser == "browser_call_once_run_idle" and liveness_calls == 2:
            await old_browser_call.acquire()
        return run_live_at_first and liveness_calls == 1

    liveness = AsyncMock(side_effect=_liveness)
    lifecycle: list[tuple[str, str]] = []

    async def _close(_org: str, session_id: str, **_kwargs: object) -> bool:
        lifecycle.append(("close", session_id))
        return True

    close = AsyncMock(side_effect=_close)

    def _release_driver(
        _org: str, attached: AttachedBrowserDriver, *, unwinding_operations: set[asyncio.Task[object]] | None
    ) -> asyncio.Future[None]:
        async def _release() -> None:
            if unwinding_operations:
                await asyncio.wait(unwinding_operations)
            lifecycle.append(("release", attached.session_id))

        return asyncio.ensure_future(_release())

    monkeypatch.setattr(run_execution, "_run_in_a_minted_browser_is_still_live", liveness)
    monkeypatch.setattr(run_execution, "close_browser_session_quietly", close)
    monkeypatch.setattr(run_execution, "start_browser_driver_release", _release_driver)
    monkeypatch.setattr(runtime, "_SESSION_CLEANUP_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(forge_app.BROWSER_MANAGER, "end_session_activity_renewal", MagicMock())
    ctx = make_build_test_ctx(harness, monkeypatch)
    ctx.attached_browser_drivers["pbs_old"] = AttachedBrowserDriver("pbs_old", MagicMock())
    unwinding = asyncio.Event()
    if old_browser == "browser_operation_unwinding":
        ctx.admitted_browser_operations["pbs_old"] = {asyncio.create_task(unwinding.wait())}
    loop = asyncio.get_running_loop()
    for session_id in ("pbs_run", "pbs_old"):
        ctx.minted_browser_renewal_checks[session_id] = loop.call_later(3600, lambda: None)
    if run_browser == "fresh":
        install_fresh_run_browser(monkeypatch, "pbs_run")
        ctx.frontier_resume_session_id = None
    _ledger_with_superseded_browser(ctx, "wr_resumed" if run_browser == "resumed" else None)
    old_browser_call = browser_session_lock(ctx, session_id="pbs_old")
    if old_browser == "browser_call_in_flight":
        await old_browser_call.acquire()
    before = set(run_execution._DETACHED_CLEANUP_TASKS)

    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(ctx, fire_when=owned.polled)
    await settle_cancelled_tools()

    adopted = adopted_detached_tasks(before)
    try:
        if old_browser in ("browser_call_in_flight", "browser_call_once_run_idle"):
            close.assert_not_awaited()
            old_browser_call.release()
            await settle_cancelled_tools()
        if old_browser == "browser_operation_unwinding":
            close.assert_not_awaited()
            unwinding.set()
            await settle_cancelled_tools()
        close.assert_awaited_once_with("org-1", "pbs_old", reason=BrowserSessionCloseReason.test_superseded)
        assert lifecycle == [("release", "pbs_old"), ("close", "pbs_old")]
        assert "pbs_old" not in ctx.attached_browser_drivers
        assert ctx.minted_browser_sessions == {"pbs_run": OWNED_RUN_ID, "pbs_sibling": None, "pbs_chat": "wr_on_chat"}
        assert set(ctx.minted_browser_renewal_checks) == {"pbs_run"}
        binding = resolve_browser_session_binding(ctx, {BROWSER_TARGET_PARAM_NAME: "last_run"})
        assert binding.session_id_override is None
        assert binding.unavailable_reason == ctx.last_run_binding_unavailable_reason
        assert ctx.last_run_blocks_browser_session_id is None

        run_execution._commit_run_blocks_record(
            ctx, {"ok": False, "data": {"workflow_run_id": "wr_old", "browser_session_id": "pbs_old", "blocks": []}}
        )
        assert ctx.last_run_blocks_browser_session_id is None
        assert ctx.last_run_binding_unavailable_reason == binding.unavailable_reason

        close.reset_mock()
        liveness.side_effect = None
        liveness.return_value = False
        await run_execution.close_minted_browser_sessions(ctx)
        assert {call.args[1] for call in close.await_args_list} == {"pbs_run", "pbs_sibling", "pbs_chat"}
    finally:
        for check in ctx.minted_browser_renewal_checks.values():
            check.cancel()
        for task in adopted:
            task.cancel()
        await asyncio.gather(*adopted, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_resume_still_before_submission_keeps_its_browser_from_a_sibling_that_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running"
    )
    owned = OwnedRunRow(monkeypatch)
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(run_execution, "close_browser_session_quietly", close)
    monkeypatch.setattr(run_execution, "_run_in_a_minted_browser_is_still_live", AsyncMock(return_value=False))
    install_fresh_run_browser(monkeypatch, "pbs_new")
    resume_stalled = asyncio.Event()
    real_unavailable_refusal = run_execution._canonical_workflow_unavailable_refusal

    async def _stall_the_resume(stalled_ctx: EmberContext) -> dict[str, Any] | None:
        if not resume_stalled.is_set():
            resume_stalled.set()
            await asyncio.Event().wait()
        return await real_unavailable_refusal(stalled_ctx)

    monkeypatch.setattr(run_execution, "_canonical_workflow_unavailable_refusal", _stall_the_resume)
    ctx = make_build_test_ctx(harness, monkeypatch)
    ctx.minted_browser_sessions.update({"pbs_run": "wr_resumed", "pbs_new": None})
    before = set(run_execution._DETACHED_CLEANUP_TASKS)

    resume = asyncio.create_task(
        _run_blocks_and_collect_debug({"block_labels": ["extract_heading"], "parameters": {}}, ctx)
    )
    await resume_stalled.wait()
    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(ctx, fire_when=owned.polled)
    await settle_cancelled_tools()

    adopted = adopted_detached_tasks(before)
    try:
        assert "pbs_run" not in {call.args[1] for call in close.await_args_list}
        assert ctx.minted_browser_sessions == {"pbs_run": None, "pbs_new": OWNED_RUN_ID}

        resume.cancel()
        await asyncio.gather(resume, return_exceptions=True)
        assert ctx.minted_browser_sessions == {"pbs_run": "wr_resumed", "pbs_new": OWNED_RUN_ID}
    finally:
        resume.cancel()
        for task in adopted:
            task.cancel()
        await asyncio.gather(resume, *adopted, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_on_settings_check", [True, False], ids=["after_preparation", "at_dispatch_check"])
async def test_a_resume_refused_after_preparation_lets_its_rerun_close_the_browser_it_left(
    monkeypatch: pytest.MonkeyPatch, refused_on_settings_check: bool
) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch,
        workflow_yaml=SEARCH_THEN_SELECT_WORKFLOW_YAML.replace(
            "the selected result.", "the first of {{ run_search_output }}."
        ),
        polled_status="running",
    )
    owned = OwnedRunRow(monkeypatch)
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(run_execution, "close_browser_session_quietly", close)
    monkeypatch.setattr(run_execution, "_run_in_a_minted_browser_is_still_live", AsyncMock(return_value=False))
    install_fresh_run_browser(monkeypatch, "pbs_new")
    ctx = make_build_test_ctx(harness, monkeypatch)
    refusals = refuse_seeded_origin_output_once(monkeypatch, ctx, on_settings_check=refused_on_settings_check)
    ctx.minted_browser_sessions.update({"pbs_run": "wr_resumed", "pbs_new": None})
    before = set(run_execution._DETACHED_CLEANUP_TASKS)

    with pytest.raises(TimeoutError):
        await _build_test_under_backstop(
            ctx,
            fire_when=owned.polled,
            block_labels=("run_search", "select_first_result"),
            labels_to_execute=["select_first_result"],
            block_outputs_to_seed={"run_search": {"results": []}},
            frontier_start_label="select_first_result",
        )
    await settle_cancelled_tools()

    adopted = adopted_detached_tasks(before)
    try:
        assert refusals == []
        close.assert_awaited_once_with("org-1", "pbs_run", reason=BrowserSessionCloseReason.test_superseded)
        assert ctx.minted_browser_sessions == {"pbs_new": OWNED_RUN_ID}
    finally:
        for task in adopted:
            task.cancel()
        await asyncio.gather(*adopted, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_test_whose_submission_fails_closes_no_earlier_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await install_run_blocks_harness(
        monkeypatch, workflow_yaml=HANDBACK_WORKFLOW_YAML, polled_status="running", dispatch_to_worker=True
    )
    OwnedRunRow(monkeypatch)
    harness["worker_execute"].side_effect = RuntimeError("submission refused")
    close = AsyncMock(return_value=True)
    monkeypatch.setattr(run_execution, "close_browser_session_quietly", close)
    ctx = make_build_test_ctx(harness, monkeypatch)
    _ledger_with_superseded_browser(ctx)

    with pytest.raises(RuntimeError, match="submission refused"):
        await _run_blocks_and_collect_debug({"block_labels": ["extract_heading"], "parameters": {}}, ctx)
    await settle_cancelled_tools()

    close.assert_not_awaited()
    assert ctx.minted_browser_sessions["pbs_old"] == "wr_old"
    assert ctx.minted_browser_sessions["pbs_run"] == OWNED_RUN_ID
    assert ctx.last_run_blocks_browser_session_id == "pbs_old"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runnable_id", "runs", "children", "expected_live"),
    [
        pytest.param(
            OWNED_RUN_ID,
            {OWNED_RUN_ID: WorkflowRunStatus.completed},
            {},
            True,
            id="terminal-row-still-holds-session-lease",
        ),
        pytest.param(
            None,
            {
                OWNED_RUN_ID: WorkflowRunStatus.completed,
                "wr_child": WorkflowRunStatus.completed,
                "wr_grandchild": WorkflowRunStatus.running,
            },
            {OWNED_RUN_ID: ["wr_child"], "wr_child": ["wr_grandchild"]},
            True,
            id="live-grandchild-inherited-browser",
        ),
        pytest.param(
            None,
            {
                OWNED_RUN_ID: WorkflowRunStatus.completed,
                "wr_child": WorkflowRunStatus.completed,
                "wr_grandchild": WorkflowRunStatus.completed,
            },
            {OWNED_RUN_ID: ["wr_child"], "wr_child": ["wr_grandchild"]},
            False,
            id="all-descendants-terminal-and-lease-released",
        ),
    ],
)
async def test_minted_browser_liveness_includes_lease_and_all_descendants(
    monkeypatch: pytest.MonkeyPatch,
    runnable_id: str | None,
    runs: dict[str, WorkflowRunStatus],
    children: dict[str, list[str]],
    expected_live: bool,
) -> None:
    from skyvern.forge import app as forge_app

    async def _get_run(run_id: str, _organization_id: str) -> SimpleNamespace | None:
        status = runs.get(run_id)
        return SimpleNamespace(workflow_run_id=run_id, status=status) if status is not None else None

    async def _get_children(*, parent_workflow_run_id: str, organization_id: str) -> list[SimpleNamespace]:
        return [SimpleNamespace(workflow_run_id=child_id) for child_id in children.get(parent_workflow_run_id, [])]

    monkeypatch.setattr(
        forge_app.PERSISTENT_SESSIONS_MANAGER,
        "get_session",
        AsyncMock(return_value=SimpleNamespace(runnable_id=runnable_id)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE,
        "workflow_runs",
        SimpleNamespace(
            get_workflow_run=AsyncMock(side_effect=_get_run),
            get_workflow_runs_by_parent_workflow_run_id=AsyncMock(side_effect=_get_children),
        ),
    )

    assert (
        await run_execution._run_in_a_minted_browser_is_still_live("pbs_minted", OWNED_RUN_ID, "org-1")
    ) is expected_live


@pytest.mark.asyncio
async def test_minted_browser_liveness_fails_closed_when_session_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge import app as forge_app

    monkeypatch.setattr(
        forge_app.PERSISTENT_SESSIONS_MANAGER,
        "get_session",
        AsyncMock(side_effect=RuntimeError("database is down")),
    )

    assert await run_execution._run_in_a_minted_browser_is_still_live("pbs_minted", OWNED_RUN_ID, "org-1")


def _kept_run_reads(monkeypatch: pytest.MonkeyPatch, *, runs: dict[str, tuple[WorkflowRunStatus, str | None]]) -> None:
    monkeypatch.setattr(
        forge_app.PERSISTENT_SESSIONS_MANAGER, "get_session", AsyncMock(return_value=SimpleNamespace(runnable_id=None))
    )

    async def _children(*, parent_workflow_run_id: str, organization_id: str) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(workflow_run_id=rid)
            for rid, (_, parent) in runs.items()
            if parent == parent_workflow_run_id
        ]

    monkeypatch.setattr(
        forge_app.DATABASE,
        "workflow_runs",
        SimpleNamespace(
            get_workflow_run=AsyncMock(
                side_effect=lambda run_id, _org: SimpleNamespace(workflow_run_id=run_id, status=runs[run_id][0])
            ),
            get_workflow_runs_by_parent_workflow_run_id=AsyncMock(side_effect=_children),
        ),
    )


@pytest.mark.asyncio
async def test_a_kept_browser_stays_renewed_while_a_child_run_outlives_its_final_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = stamping_browser_manager(monkeypatch)
    monkeypatch.setattr(forge_app, "BROWSER_MANAGER", manager)
    monkeypatch.setattr(run_execution, "RUN_BLOCKS_POLL_INTERVAL_SECONDS", 0)
    runs = {OWNED_RUN_ID: (WorkflowRunStatus.completed, None), "wr_child": (WorkflowRunStatus.running, OWNED_RUN_ID)}
    _kept_run_reads(monkeypatch, runs=runs)
    closed = asyncio.Event()

    async def _close(*_args: object, **_kwargs: object) -> bool:
        closed.set()
        return True

    monkeypatch.setattr(run_execution, "close_browser_session_quietly", _close)
    ctx = make_ember_ctx()
    ctx.minted_browser_sessions["pbs_kept"] = OWNED_RUN_ID

    try:
        await run_execution.close_minted_browser_sessions(ctx)
        for _ in range(20):
            await asyncio.sleep(0)
        assert not closed.is_set()
        assert "pbs_kept" in manager._renewable_session_ids()

        runs["wr_child"] = (WorkflowRunStatus.completed, OWNED_RUN_ID)
        await asyncio.wait_for(closed.wait(), timeout=1)
        for _ in range(5):
            await asyncio.sleep(0)
        assert "pbs_kept" not in manager._renewable_session_ids()
    finally:
        await stop_activity_renewer(manager)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_stamp_fails", [False, True])
async def test_a_kept_browser_stops_renewing_at_the_cap(
    monkeypatch: pytest.MonkeyPatch, first_stamp_fails: bool
) -> None:
    touch = AsyncMock(side_effect=[RuntimeError("db down"), None] if first_stamp_fails else None)
    manager = stamping_browser_manager(monkeypatch, touch)
    monkeypatch.setattr(forge_app, "BROWSER_MANAGER", manager)
    monkeypatch.setattr(run_execution, "_KEPT_RUN_ACTIVITY_RENEWAL_CAP_SECONDS", 0.05)

    renewal = asyncio.create_task(run_execution._renew_kept_browser_activity("pbs_kept"))
    try:
        await asyncio.sleep(0.01)
        assert "pbs_kept" in manager._renewable_session_ids()
        await asyncio.wait_for(renewal, timeout=1)
        assert "pbs_kept" not in manager._renewable_session_ids()
    finally:
        renewal.cancel()
        await stop_activity_renewer(manager)


def test_a_build_test_acquisition_copy_records_into_the_turns_minted_browser_ledger() -> None:
    """Build-test acquisition mints into a ``replace(ctx)`` copy, so the ledger the turn closes from
    has to be the same object -- a copied one would silently leave every test browser open."""
    ctx = make_ember_ctx()
    acquisition_ctx = replace(ctx)
    acquisition_ctx.minted_browser_sessions["pbs_minted"] = None

    assert ctx.minted_browser_sessions == {"pbs_minted": None}
