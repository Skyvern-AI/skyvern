import asyncio
from typing import Any, Sequence


async def collect(tasks: Sequence[asyncio.Task]) -> list[Any]:
    """Return results in input order, cancelling pending tasks if one fails."""

    if not tasks:
        return []

    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)

    for p in pending:
        p.cancel()

    await asyncio.gather(*pending, return_exceptions=True)

    for task in done:
        exc = task.exception()
        if exc:
            raise exc

    return [task.result() for task in tasks]
