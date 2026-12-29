"""Lets a cold inline CodeBlock pick its browser from the URL its code first navigates to."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import math
import textwrap
from collections.abc import Awaitable, Callable, Collection
from typing import Any
from urllib.parse import urlsplit


def opens_with_navigation(code: str, browser_names: Collection[str]) -> bool:
    """True when the first top-level statement naming the browser is `[target =] await page.goto(...)`.

    No earlier statement and none of the goto's arguments may name `browser_names`, so the code reads nothing
    from a browser before it says where to go. Any other shape keeps the browser that exists before the code runs.
    """
    try:
        tree = ast.parse(textwrap.dedent(code))
    except (SyntaxError, ValueError):
        return False
    names = frozenset(browser_names)
    for statement in tree.body:
        if not _referenced_names(statement) & names:
            continue
        call = _awaited_page_goto(statement)
        if call is None:
            return False
        targets = statement.targets if isinstance(statement, ast.Assign) else []
        if isinstance(statement, ast.AnnAssign):
            targets = [statement.target, statement.annotation]
        return not any(_referenced_names(node) & names for node in [*call.args, *call.keywords, *targets])
    return False


# The secure runner lets code read its own namespace through these, reaching any name without spelling it.
_NAMESPACE_READERS = frozenset({"globals", "locals", "vars"})


def names_before_goto(code: str, names: Collection[str]) -> bool:
    """True when `names`, or a dynamic read of the code's namespace, appear up to its first top-level
    `await page.goto(...)`, or the code cannot be read: a URL the code may have built from them then never reaches
    browser routing. A goto inside a helper, branch or loop does not end the scan, since it may not run first."""
    try:
        tree = ast.parse(textwrap.dedent(code))
    except (SyntaxError, ValueError):
        return True
    watched = frozenset(names)
    if not watched:
        return False
    for statement in tree.body:
        if _referenced_names(statement) & (watched | _NAMESPACE_READERS):
            return True
        if _awaited_page_goto(statement) is not None:
            return False
    return False


def uses_page(code: str) -> bool:
    """True when the code names `page` or reads its own namespace dynamically. Code that cannot be read never runs."""
    try:
        tree = ast.parse(textwrap.dedent(code))
    except (SyntaxError, ValueError):
        return False
    return bool(_referenced_names(tree) & (_NAMESPACE_READERS | {"page"}))


def _referenced_names(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            found.add(child.id)
        elif isinstance(child, (ast.Global, ast.Nonlocal)):
            found.update(child.names)
    return found


def _awaited_page_goto(statement: ast.stmt) -> ast.Call | None:
    value = statement.value if isinstance(statement, (ast.Expr, ast.Assign, ast.AnnAssign)) else None
    if not isinstance(value, ast.Await) or not isinstance(value.value, ast.Call):
        return None
    func = value.value.func
    if isinstance(func, ast.Attribute) and func.attr == "goto" and isinstance(func.value, ast.Name):
        return value.value if func.value.id == "page" else None
    return None


def routable_url(url: object) -> str | None:
    """The URL browser routing may use: an absolute http(s) address, nothing else."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
    except ValueError:
        # An unclosed IPv6 bracket, say: the code's own goto then fails as it would with no routing.
        return None
    return url if parts.scheme in ("http", "https") and hostname else None


class FirstNavigationGate:
    """Stands in for `page` until the code's first `page.goto`; the run's browser is acquired with that URL."""

    __slots__ = ("__binder", "__budget", "__closed", "__deadline", "__page", "__target", "__task")

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.__target: asyncio.Future[object] = loop.create_future()
        self.__page: asyncio.Future[Any] = loop.create_future()
        self.__binder: Callable[..., None] | None = None
        self.__deadline: asyncio.Timeout | None = None
        self.__budget: float | None = None
        self.__closed = False
        self.__task: asyncio.Task[dict[str, Any]] | None = None

    async def goto(self, *args: Any, **kwargs: Any) -> Any:
        if self.__target.done():
            raise RuntimeError("The page is not available until its first navigation completes")
        loop = asyncio.get_running_loop()
        deadline, remaining = self.__deadline, None
        # Browser startup is not the code's time: pause its timeout until the page is handed over.
        if deadline is not None and (when := deadline.when()) is not None:
            remaining = when - loop.time()
            with contextlib.suppress(RuntimeError):
                deadline.reschedule(None)
        self.__budget = remaining
        self.__target.set_result(args[0] if args else kwargs.get("url"))
        try:
            page = await self.__page
        finally:
            if deadline is not None and remaining is not None:
                with contextlib.suppress(RuntimeError):
                    deadline.reschedule(loop.time() + remaining)
        # Arguments pass through untouched, so a malformed call fails on the real page exactly as it would there.
        return await page.goto(*args, **kwargs)

    def _bind_with(self, binder: Callable[..., None]) -> None:
        self.__binder = binder

    def start(self, user_function: Callable[[], Awaitable[dict[str, Any]]], timeout_seconds: float) -> None:
        async def budgeted() -> dict[str, Any]:
            async with asyncio.timeout(timeout_seconds) as deadline:
                self.__deadline = deadline
                return await user_function()

        async def run() -> dict[str, Any]:
            if timeout_seconds <= 0:
                return await user_function()
            # wait_for is there for the cancellation semantics the ordinary path's wait_for has on each Python
            # version; the pausable timeout inside is the code's budget, so wait_for gets no deadline of its own.
            return await asyncio.wait_for(budgeted(), timeout=math.inf)

        self.__task = asyncio.create_task(run())

    async def first_target(self) -> str | None:
        """The routable URL of the code's first navigation; None once it ends or fails before navigating."""
        task, target = self.__task, self.__target
        assert task is not None
        waiters: set[asyncio.Future[Any]] = {task, target}
        while not (task.done() or target.done()):
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                # Passed on as awaiting the code would pass it: the code's own wait_for decides how it ends.
                task.cancel()
        if task.cancelled():
            raise asyncio.CancelledError
        return routable_url(target.result()) if target.done() else None

    def open(self, page: Any, **helpers: Any) -> None:
        """Binds the real page and its helpers into the code's globals, then lets the first navigation run."""
        if self.__binder is not None:
            # The code's clock is paused at what is left of its timeout; time-bound helpers get no more than that.
            self.__binder(page, execution_budget_seconds=self.__budget, **helpers)
        if not self.__page.done():
            self.__page.set_result(page)

    async def result(self) -> dict[str, Any]:
        assert self.__task is not None
        return await self.__task

    async def aclose(self) -> None:
        """Stops code the block no longer waits for and waits for it to unwind; its outcome is read here so it is
        never reported as lost."""
        task = self.__task
        if task is None or self.__closed:
            return
        self.__closed = True
        task.add_done_callback(_read_outcome)
        if task.done():
            return
        task.cancel()
        closing = asyncio.current_task()
        assert closing is not None
        cancels_before = closing.cancelling()
        try:
            # Awaited, so a further cancel reaches the code the way awaiting it anywhere else would.
            await task
        except BaseException:
            # The outcome of this method's own cancel is the code's to report; the caller's own cancel still surfaces.
            if closing.cancelling() > cancels_before:
                raise


def _read_outcome(task: asyncio.Task[dict[str, Any]]) -> None:
    if not task.cancelled():
        task.exception()
