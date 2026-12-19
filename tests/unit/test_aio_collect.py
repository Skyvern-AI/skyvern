import asyncio

import pytest

from skyvern.forge.sdk.utils.aio import collect


@pytest.mark.asyncio
async def test_collect_returns_results_in_input_order() -> None:
    async def value(item: int) -> int:
        return item

    tasks = [asyncio.create_task(value(item)) for item in range(16)]

    assert await collect(tasks) == list(range(16))


@pytest.mark.asyncio
async def test_collect_returns_empty_list_for_no_tasks() -> None:
    assert await collect([]) == []


@pytest.mark.asyncio
async def test_collect_propagates_a_task_failure() -> None:
    async def succeed() -> str:
        return "ok"

    async def fail() -> str:
        raise ValueError("boom")

    tasks = [asyncio.create_task(succeed()), asyncio.create_task(fail())]

    with pytest.raises(ValueError, match="boom"):
        await collect(tasks)
