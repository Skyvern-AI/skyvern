from __future__ import annotations

import asyncio
import io
import json
import re
import secrets
import shutil
import tempfile
import threading
import weakref
from collections.abc import AsyncIterator, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, ParamSpec, TypeVar

import structlog
from fastapi import HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, TypeAdapter
from pydantic_core import PydanticSerializationError
from starlette.types import Receive, Scope, Send

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.api.files import LARGE_OUTPUTS_TEMP_DIR_PREFIX, make_run_temp_directory
from skyvern.forge.sdk.services.browser_session_artifacts import redact_downloaded_files
from skyvern.forge.sdk.utils.capped_subprocess import CappedSubprocessError, run_in_capped_subprocess
from skyvern.forge.sdk.workflow.large_output_split import PIECES, split_outputs
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunOutputParameter

LOG = structlog.get_logger()
P = ParamSpec("P")
T = TypeVar("T")
LARGE_OUTPUTS_TEXT_LENGTH = 1024 * 1024
_BLOCK_SIZE = 256 * 1024
_READERS = 1
_WAIT_SECONDS = 60
_ANSWER_SECONDS = 90
_RETRY_AFTER_SECONDS = 30
_STORED_BYTES = 2 * 1024 * 1024 * 1024
# Finished outputs that an answer can still read, with their organization and size. Only the event loop changes this.
_STORED: dict[BinaryIO, tuple[str, int]] = {}
_OUTPUTS_ADAPTER = TypeAdapter(dict[str, Any])
_CHILDREN = ThreadPoolExecutor(max_workers=2)
_SEMAPHORES = weakref.WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Semaphore]()


# These signals must pass through ordinary exception handlers, including the Task V2 fallback.
class LargeOutputsFound(BaseException):
    """The outputs are too large to decode on the event loop. Take a place and build again."""

    def __init__(self, organization_id: str) -> None:
        super().__init__(organization_id)
        self.organization_id = organization_id


class LargeOutputsNotSplit(BaseException):
    """No child could split the outputs. Build again and decode them in process."""


class LargeOutputsBusy(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"The server is busy with very large run outputs. Try again in {_RETRY_AFTER_SECONDS} seconds.",
            headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
        )


def _semaphore(name: str, places: int) -> asyncio.Semaphore:
    return _SEMAPHORES.setdefault((asyncio.get_running_loop(), name), asyncio.Semaphore(places))


async def _in_thread(function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    thread = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(thread)
    except asyncio.CancelledError:
        # A cancellation does not stop the thread. Its files belong to the build, so the build must not end before it.
        await asyncio.gather(thread, return_exceptions=True)
        raise


async def _wait_for_room(most: int, organization_id: str | None = None) -> None:
    while True:
        for file in [file for file in _STORED if file.closed]:
            del _STORED[file]
        if sum(size for owner, size in _STORED.values() if organization_id in (None, owner)) < most:
            return
        await asyncio.sleep(1)


@asynccontextmanager
async def large_outputs_place(organization_id: str) -> AsyncIterator[LargeOutputs]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    # The load balancer closes silent requests after 120 seconds. End the wait early enough for a build to finish.
    limit = asyncio.timeout(_WAIT_SECONDS)
    try:
        async with limit, _semaphore(organization_id, 3):
            await _wait_for_room(_STORED_BYTES * 3 // 4, organization_id)
            async with _semaphore("process", 4):
                await _wait_for_room(_STORED_BYTES)
                limit.reschedule(started + _ANSWER_SECONDS)
                large_outputs = LargeOutputs(waited_seconds=loop.time() - started)
                async with large_outputs.places:
                    try:
                        yield large_outputs
                        # If the limit has stopped the build, this raises, so that an incomplete answer never goes out.
                        limit.reschedule(None)
                    finally:
                        if large_outputs.folder is not None:
                            await _in_thread(shutil.rmtree, large_outputs.folder, ignore_errors=True)
    except Exception:
        if limit.expired():
            raise LargeOutputsBusy from None
        raise


class LargeOutputs:
    """The large outputs of one run: split by a child for the build, then one finished file for all its answers."""

    def __init__(self, waited_seconds: float = 0, in_process: bool = False) -> None:
        self._waited_seconds = waited_seconds
        self._in_process = in_process
        self._nonce = secrets.token_hex(16)
        self.stand_in: dict[str, None] = {self._nonce: None}
        self.artifact_urls: list[str] = []
        self.folder: str | None = None
        self._pieces: Path | None = None
        self._encoding_error: str | None = None
        self._file: BinaryIO = io.BytesIO()
        self._lock = threading.Lock()
        self.places = AsyncExitStack()
        # Usual rows need about 9 times the length of their text.
        self._memory_per_character = 12

    def close(self) -> None:
        self._file.close()

    async def reserve_large_memory(self) -> None:
        # Very many tiny values need up to 30 times the length of their text, so one build at a time may take that much.
        if self._memory_per_character == 12:
            await self.places.enter_async_context(_semaphore("large memory", 1))
            self._memory_per_character = 32

    async def load(
        self, organization_id: str, workflow_run_id: str, *, withhold_files: bool
    ) -> list[WorkflowRunOutputParameter]:
        self._organization_id = organization_id
        rows: list[tuple[str, datetime]] = []
        values: list[Any] = []
        total = largest = 0

        async def receive(output_parameter_id: str, created_at: datetime, text: str | None) -> None:
            nonlocal total, largest
            if self.folder is None:
                values.append(json.loads(text) if text is not None else None)
            else:
                text = "null" if text is None else text
                total += len(text)
                largest = max(largest, len(text))
                path = Path(self.folder) / f"{len(rows)}.json"
                await _in_thread(path.write_text, text, encoding="utf-8")
            rows.append((output_parameter_id, created_at))

        stream = app.DATABASE.workflow_runs.stream_workflow_run_output_texts
        if self._in_process:
            await stream(workflow_run_id, receive)
        else:
            try:
                self.folder = folder = make_run_temp_directory(prefix=LARGE_OUTPUTS_TEMP_DIR_PREFIX)
                await stream(workflow_run_id, receive)
                marks = ("/v1/artifacts/", settings.AWS_S3_BUCKET_UPLOADS, settings.AWS_S3_BUCKET_ARTIFACTS)
                cancel_event = threading.Event()

                def split() -> list[Any]:
                    return run_in_capped_subprocess(
                        split_outputs,
                        folder,
                        len(rows),
                        self._nonce,
                        tuple(mark for mark in marks if mark),
                        redact_downloaded_files if withhold_files else None,
                        memory_limit_bytes=256 * 1024 * 1024 + self._memory_per_character * largest,
                        max_result_bytes=32 * 1024 * 1024,
                        timeout_seconds=60,
                        log_fields={
                            "organization_id": organization_id,
                            "workflow_run_id": workflow_run_id,
                            "output_count": len(rows),
                            "text_length": total,
                            "waited_seconds": self._waited_seconds,
                        },
                        cancel_event=cancel_event,
                    )

                delays = iter((1, 2, 4, 8, 15))
                while True:
                    job = _CHILDREN.submit(split)
                    child = asyncio.wrap_future(job)
                    try:
                        values = await asyncio.shield(child)
                        break
                    except asyncio.CancelledError:
                        cancel_event.set()
                        if not job.cancel():
                            with suppress(Exception):
                                await asyncio.shield(child)
                        raise
                    except CappedSubprocessError as exc:
                        if exc.kind == "no_headroom" and (delay := next(delays, None)):
                            await asyncio.sleep(delay)
                        elif exc.kind in ("out_of_memory", "crashed") and self._memory_per_character == 12:
                            await self.reserve_large_memory()
                        else:
                            raise
                    finally:
                        # A failed child keeps its exception, and the exception keeps this frame.
                        del child, job
                self._pieces = Path(folder) / PIECES
            except (CappedSubprocessError, OSError) as exc:
                if isinstance(exc, OSError):
                    LOG.warning("Failed to load large workflow outputs", workflow_run_id=workflow_run_id, exc_info=True)
                raise LargeOutputsNotSplit from None

        return [
            WorkflowRunOutputParameter(
                workflow_run_id=workflow_run_id, output_parameter_id=parameter_id, created_at=created_at, value=value
            )
            for (parameter_id, created_at), value in zip(rows, values, strict=True)
        ]

    async def seal(self, outputs: dict[str, Any], artifact_urls: Iterable[str]) -> dict[str, None]:
        def finish() -> None:
            self.artifact_urls = list(dict.fromkeys(artifact_urls))
            try:
                data = _OUTPUTS_ADAPTER.dump_json(outputs, by_alias=True)
            except PydanticSerializationError as exc:
                self._encoding_error = str(exc)
                return
            for on_disk in (True, False):
                try:
                    self._write(tempfile.TemporaryFile(dir=settings.TEMP_PATH) if on_disk else io.BytesIO(), data)
                    return
                except OSError:
                    LOG.warning("Failed to store large workflow outputs", on_disk=on_disk, exc_info=True)
            raise LargeOutputsNotSplit

        await _in_thread(finish)
        if self._encoding_error is None:
            _STORED[self._file] = self._organization_id, self._length
        return self.stand_in

    def _write(self, file: BinaryIO, data: bytes) -> None:
        view = memoryview(data)
        start = 0
        if self._pieces is not None:
            with self._pieces.open("rb") as pieces:
                for match in re.finditer(rb'"%b:(\d+):(\d+)"' % self._nonce.encode(), data):
                    file.write(view[start : match.start()])
                    pieces.seek(int(match[1]))
                    remaining = int(match[2])
                    while remaining and (block := pieces.read(min(remaining, _BLOCK_SIZE))):
                        file.write(block)
                        remaining -= len(block)
                    if remaining:
                        raise OSError("Short read from output pieces")
                    start = match.end()
        file.write(view[start:])
        file.flush()
        self._length = file.tell()
        self._file = file
        weakref.finalize(self, file.close)

    def response(self, content: BaseModel | dict[str, Any]) -> Response:
        data = TypeAdapter(type(content)).dump_json(content, by_alias=True)
        prefix, marker, suffix = data.partition(b'{"%b":null}' % self._nonce.encode())
        if not marker:
            return Response(data, media_type="application/json")
        if self._encoding_error is not None:
            raise PydanticSerializationError(self._encoding_error)
        length = len(prefix) + self._length + len(suffix)
        return _StoredResponse(
            self._body(prefix, suffix), media_type="application/json", headers={"Content-Length": str(length)}
        )

    async def read(self, limit: int) -> bytes | None:
        """The finished outputs as JSON, or None if they are longer than ``limit`` bytes."""
        if self._encoding_error is not None:
            raise PydanticSerializationError(self._encoding_error)
        if self._length > limit:
            return None
        return b"".join([block async for block in self._body(b"", b"")])

    async def _body(self, prefix: bytes, suffix: bytes) -> AsyncIterator[bytes]:
        readers = _semaphore("readers", _READERS)
        yield prefix
        for offset in range(0, self._length, _BLOCK_SIZE):
            async with readers:
                block = await run_in_threadpool(self._read, offset)
            yield block
        yield suffix

    def _read(self, offset: int) -> bytes:
        count = min(_BLOCK_SIZE, self._length - offset)
        with self._lock:
            self._file.seek(offset)
            block = self._file.read(count)
        if len(block) != count:
            raise RuntimeError("Short read from workflow outputs")
        return block


class _StoredResponse(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The server also reports a disconnect when it starts to shut down, and a started answer must still end.
        await self.stream_response(send)
        if self.background is not None:
            await self.background()
