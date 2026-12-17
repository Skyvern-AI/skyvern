"""The Python end of the assist helper protocol: one JSON object per line over the helper's stdin and stdout."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Any

import structlog

LOG = structlog.get_logger()

# A 1280-wide JPEG frame is a few hundred KB of base64 on one line; asyncio's default line limit is 64 KiB.
LINE_LIMIT = 64 * 1024 * 1024
BYE_SECONDS = 2.0


class HelperError(Exception):
    """The helper answered a request with ok=false; `code` is its error string."""

    def __init__(self, op: str, code: str) -> None:
        self.op, self.code = op, code
        super().__init__(f"{op}: {code}")


class HelperGone(Exception):
    """The helper exited or closed its stdout, so no request can be answered."""


class Helper:
    """A running helper process. Replies are matched to requests by id; events go to `on_event`."""

    def __init__(self, command: Sequence[str], on_event: Callable[[dict[str, Any]], None], log: IO[str] | None) -> None:
        self.command, self.on_event, self.log = list(command), on_event, log
        self.process: asyncio.subprocess.Process | None = None
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.ids = itertools.count(1)
        self.reader: asyncio.Task[None] | None = None
        self.gone: str | None = None

    async def start(self) -> None:
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=self.log if self.log is not None else asyncio.subprocess.DEVNULL,
            limit=LINE_LIMIT,
        )
        self.reader = asyncio.create_task(self.read())

    async def read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    LOG.warning("Assist helper wrote a line that is not JSON", line=line[:200])
                    continue
                if not isinstance(message, dict):
                    continue
                if "event" in message and "id" not in message:
                    self.on_event(message)
                    continue
                future = self.pending.pop(str(message.get("id")), None)
                if future is not None and not future.done():
                    future.set_result(message)
        finally:
            code = await self.process.wait()
            self.gone = f"the helper exited with code {code}"
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(HelperGone(self.gone))
            self.pending.clear()
            self.on_event({"event": "helper_exited", "code": code})

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        """Send one request and wait for its reply. An ok=false reply raises HelperError with the helper's code."""
        if self.gone or self.process is None or self.process.stdin is None:
            raise HelperGone(self.gone or "the helper is not running")
        request_id = str(next(self.ids))
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            self.process.stdin.write((json.dumps({"id": request_id, "op": op, **fields}) + "\n").encode())
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            self.pending.pop(request_id, None)
            raise HelperGone(f"the helper closed its input ({error})") from None
        reply = await future
        if not reply.get("ok"):
            raise HelperError(op, str(reply.get("error") or "unknown"))
        return reply

    async def close(self) -> None:
        if self.process is None:
            return
        if self.process.returncode is None and not self.gone:
            with contextlib.suppress(HelperGone, HelperError, TimeoutError):
                await asyncio.wait_for(self.request("bye"), BYE_SECONDS)
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), BYE_SECONDS)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
        if self.reader is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.reader


def helper_command(helper_path: str | None, fake: bool, fake_args: Sequence[str] = ()) -> list[str]:
    if fake:
        return [sys.executable, "-m", "skyvern.assist.fake_helper", *fake_args]
    if not helper_path:
        raise ValueError("Pass --helper with the path to skyvern-assist-helper, or --fake.")
    path = Path(helper_path).expanduser()
    if not path.is_file():
        raise ValueError(f"No helper binary at {path}.")
    return [str(path)]
