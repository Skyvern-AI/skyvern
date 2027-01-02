import asyncio

import pytest

from skyvern.forge.sdk.utils.aio import collect


@pytest.mark.asyncio
async def test_collect_returns_results_in_input_order() -> None:
    first = asyncio.create_task(asyncio.sleep(0, result="first"))
    second = asyncio.create_task(asyncio.sleep(0, result="second"))

    assert await collect([second, first, first]) == ["second", "first", "first"]


@pytest.mark.asyncio
async def test_collect_returns_empty_list_for_no_tasks() -> None:
    assert await collect([]) == []


@pytest.mark.asyncio
async def test_collect_cancels_pending_tasks_before_propagating_failure() -> None:
    async def fail() -> None:
        raise ValueError("boom")

    pending = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(ValueError, match="boom"):
        await asyncio.wait_for(collect([pending, asyncio.create_task(fail())]), timeout=1)

    assert pending.cancelled()
