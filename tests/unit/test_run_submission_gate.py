import asyncio

import pytest
from fastapi import HTTPException

from skyvern.forge import app
from skyvern.forge.sdk.core import run_submission_gate
from skyvern.forge.sdk.core.run_submission_gate import (
    DISABLE_RUN_SUBMISSION_GATE_FLAG,
    RETRY_AFTER_SECONDS,
    RunSubmissionGate,
    run_submission_slot,
)
from tests.unit._workflow_block_engine_fakes import FakeExperimentationProvider

# A leaked slot must fail the test, not hang it: no pytest timeout is configured.
_BOUNDED_WAIT_SECONDS = 1


async def _hold_slot(gate: RunSubmissionGate, entered: asyncio.Event, release: asyncio.Event) -> None:
    async with gate.slot():
        entered.set()
        await release.wait()


@pytest.mark.asyncio
async def test_submission_that_gets_no_slot_in_time_is_rejected_before_it_dispatches() -> None:
    gate = RunSubmissionGate(limit=1, wait_seconds=0.05)
    dispatched = False

    async with gate.slot():
        with pytest.raises(HTTPException) as rejected:
            async with gate.slot():
                dispatched = True
        assert gate.waiting == 0

    assert not dispatched
    assert rejected.value.status_code == 503
    assert rejected.value.headers == {"Retry-After": str(RETRY_AFTER_SECONDS)}
    # The timed-out waiter must not have consumed the slot the holder then released.
    async with gate.slot():
        pass


@pytest.mark.asyncio
async def test_slot_is_released_when_dispatch_fails_or_the_request_is_cancelled() -> None:
    gate = RunSubmissionGate(limit=1, wait_seconds=0.05)

    with pytest.raises(RuntimeError):
        async with gate.slot():
            raise RuntimeError("dispatch failed")

    entered = asyncio.Event()
    cancelled = asyncio.create_task(_hold_slot(gate, entered, asyncio.Event()))
    await asyncio.wait_for(entered.wait(), _BOUNDED_WAIT_SECONDS)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert gate.in_flight == 0

    # A leaked slot would make this wait out its 50 ms and raise the 503.
    async with gate.slot():
        pass


@pytest.mark.parametrize(
    ("provider", "admitted"),
    [
        (FakeExperimentationProvider({DISABLE_RUN_SUBMISSION_GATE_FLAG: True}), True),
        (FakeExperimentationProvider(), False),
        (FakeExperimentationProvider(raise_error=True), False),
    ],
    ids=["kill_switch_on", "flag_absent", "flag_lookup_fails"],
)
@pytest.mark.asyncio
async def test_kill_switch_lets_submissions_past_a_full_gate_and_anything_else_keeps_the_setting(
    monkeypatch: pytest.MonkeyPatch, provider: FakeExperimentationProvider, admitted: bool
) -> None:
    full_gate = RunSubmissionGate(limit=1, wait_seconds=0.05)
    monkeypatch.setattr(run_submission_gate, "_GATE", full_gate)
    monkeypatch.setattr(app, "EXPERIMENTATION_PROVIDER", provider)
    dispatched = False

    async with full_gate.slot():
        try:
            async with run_submission_slot("o_123"):
                dispatched = True
        except HTTPException as rejected:
            assert rejected.status_code == 503

    assert dispatched is admitted
