import asyncio
import os
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar

import structlog

from skyvern.constants import SAVE_DOWNLOADED_FILES_TIMEOUT
from skyvern.forge.sdk.api.files import known_sha256_for_file
from skyvern.forge.sdk.core import skyvern_context

LOG = structlog.get_logger()

# Reading, hashing and uploading one large file ran at about 56 MB/s in production; this allows less than half of that.
MIN_SAVE_BYTES_PER_SECOND = 25_000_000

_open_timeouts: ContextVar[tuple[asyncio.Timeout, ...]] = ContextVar("download_save_timeouts", default=())
_worker_deadline: ContextVar[float | None] = ContextVar("download_save_worker_deadline", default=None)


def limit_download_saves_to(seconds: float) -> None:
    """For a worker that stops this run on its own clock: no save in the current task may be extended past this."""
    _worker_deadline.set(asyncio.get_running_loop().time() + seconds)


@asynccontextmanager
async def download_save_timeout() -> AsyncIterator[None]:
    """The time limit for one save of a run's downloads. Storage extends it, and any save limit around it, by the bytes
    it finds unsaved."""
    async with asyncio.timeout(SAVE_DOWNLOADED_FILES_TIMEOUT) as timeout:
        token = _open_timeouts.set((*_open_timeouts.get(), timeout))
        try:
            yield
        finally:
            _open_timeouts.reset(token)


def extend_download_save_timeout(files: Iterable[tuple[str, str]], saved_checksums: Mapping[str, str]) -> None:
    """Allow time to save each (uri, local path) that is not known to be saved, up to the run's own time limit."""
    timeouts = _open_timeouts.get()
    if not timeouts:
        return
    unsaved_bytes = 0
    for uri, path in files:
        with suppress(OSError):
            saved = saved_checksums.get(uri)
            if saved is None or known_sha256_for_file(path) != saved:
                unsaved_bytes += os.path.getsize(path)
    extra_seconds = unsaved_bytes / MIN_SAVE_BYTES_PER_SECOND
    if extra_seconds < 1:
        return
    context = skyvern_context.current()
    run_deadline = context.max_elapsed_deadline if context else None
    limits = [limit for limit in (run_deadline, _worker_deadline.get()) if limit is not None]
    for timeout in timeouts:
        deadline = timeout.when()
        if deadline is None or timeout.expired():
            continue
        # A run at its time limit still gets the base time, as the worker keeps some for cleanup.
        extended = max(deadline, min([deadline + extra_seconds, *limits]))
        with suppress(RuntimeError):
            timeout.reschedule(extended)
        LOG.info(
            "Extended the time to save downloaded files",
            unsaved_bytes=unsaved_bytes,
            added_seconds=round(extended - deadline),
            capped_by_run_limit=extended < deadline + extra_seconds,
        )
