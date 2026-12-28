"""Factual Copilot activity survives sidecar retirement."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from skyvern.constants import EMBER_TEST_RUN_UNSUPPORTED_CODE
from skyvern.forge.sdk.ember.narration import (
    NarratorState,
    narrator_poll_tick,
)
from skyvern.schemas.workflows import BlockType
from tests.unit.ember_test_helpers import FakeEmberStream


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal", "block_type", "error_codes", "failure_code"),
    [
        ("completed", BlockType.CODE, [], None),
        # A saved connected-account app action carries the refusal to the card as an integration action.
        ("failed", BlockType.INTEGRATION_ACTION, [EMBER_TEST_RUN_UNSUPPORTED_CODE], EMBER_TEST_RUN_UNSUPPORTED_CODE),
        ("failed", BlockType.TASK, [EMBER_TEST_RUN_UNSUPPORTED_CODE], None),
        ("failed", BlockType.INTEGRATION_ACTION, [], None),
    ],
)
async def test_pending_block_progress_and_archive_without_narrator(
    terminal: str, block_type: BlockType, error_codes: list[str], failure_code: str | None
) -> None:
    state = NarratorState(current_iteration=7)
    stream = FakeEmberStream()
    archive = {}
    seen = {}
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    status = "running"

    async def fetch():
        return [
            SimpleNamespace(
                workflow_run_block_id="wrb_1",
                label="booking",
                block_type=block_type,
                status=status,
                parent_workflow_run_block_id="wrb_step",
                error_codes=error_codes,
            )
        ]

    for index, current in enumerate(("running", terminal)):
        status = current
        await narrator_poll_tick(
            state,
            current_block_ts=stamp,
            prior_block_ts=None,
            last_block_fetch_monotonic=0,
            seen_block_states=seen,
            fetch_block_statuses=fetch,
            stream=stream,
            narrative_block_attempts=archive,
            workflow_run_id="wr_1",
        )
        assert stream.sent[index].status == current
        assert stream.sent[index].iteration == 7
        assert stream.sent[index].parent_workflow_run_block_id == "wrb_step"
    assert stream.sent[1].failure_code == failure_code
    assert archive["wrb_1"]["rawStatus"] == terminal
    assert archive["wrb_1"].get("failureCode") == failure_code
    assert archive["wrb_1"]["parentWorkflowRunBlockId"] == "wrb_step"
    assert archive["wrb_1"]["startedAt"] is not None
    assert archive["wrb_1"]["endedAt"] is not None
    assert state.running_block_id is None
