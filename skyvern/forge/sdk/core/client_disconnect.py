import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

import anyio
from starlette.requests import ClientDisconnect, Request

T = TypeVar("T")


async def cancel_on_disconnect(request: Request, work: Coroutine[Any, Any, T]) -> T:
    """Await ``work``, and cancel it once the client has gone: the server itself lets the handler run on. Only for a
    route without a request body, and uvicorn reports its own shutdown in the same way: a client who gets the 499 can
    ask again."""
    task = asyncio.create_task(work)
    disconnected = asyncio.get_running_loop().create_future()

    async def watch() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        disconnected.set_result(None)

    try:
        # Middleware may wrap receive in task groups of its own, so it is cancelled through a scope that unwinds them.
        async with anyio.create_task_group() as watchers:
            watchers.start_soon(watch)
            await asyncio.wait((task, disconnected), return_when=asyncio.FIRST_COMPLETED)
            watchers.cancel_scope.cancel()
        if not task.done():
            raise ClientDisconnect
        return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
