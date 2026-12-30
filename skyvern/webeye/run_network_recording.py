from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import structlog

from skyvern.config import settings
from skyvern.constants import BROWSER_CONTEXT_CLOSE_TIMEOUT
from skyvern.forge import app
from skyvern.forge.sdk.api.files import get_current_run_dir
from skyvern.webeye.browser_factory import HAR_CONTENT_POLICY, BrowserContextFactory

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

    from skyvern.webeye.browser_artifacts import BrowserArtifacts
    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()

START_TIMEOUT_SECONDS = 5


class RunNetworkRecording:
    """The network traffic of one run in a browser that stays open after it. Runs that share the browser each have
    their own, so the end of one doesn't stop another's."""

    def __init__(self, browser_context: BrowserContext) -> None:
        folder = get_current_run_dir(settings.HAR_PATH) or f"{settings.HAR_PATH}/{datetime.utcnow():%Y-%m-%d}"
        self._path = f"{folder}/{uuid4()}.har"
        self._browser_context = browser_context
        self._context_closed = asyncio.Event()
        browser_context.on("close", self._on_context_closed)
        # A task of its own, so that a cancelled run still learns the id that ends its recorder.
        self._har_id: asyncio.Future[str] = asyncio.ensure_future(self._start())
        self._content: asyncio.Future[bytes] | None = None
        self._deadline = 0.0
        self._too_late = False
        # A recording can also end before its run, with the browser.
        self.run_over = False

    async def _start(self) -> str:
        self._tracing = self._browser_context.tracing._impl_obj
        # The public start_har allows only one recorder in a context.
        return await self._tracing._record_into_har(
            har=self._path, page=None, update_content=HAR_CONTENT_POLICY, update_mode="full"
        )

    async def started(self) -> None:
        # A driver that answers later still starts the recorder, without holding up the run.
        async with asyncio.timeout(START_TIMEOUT_SECONDS):
            await asyncio.shield(self._har_id)

    def end(self) -> None:
        if self._content is None:
            self._deadline = asyncio.get_running_loop().time() + BROWSER_CONTEXT_CLOSE_TIMEOUT
            self._content = asyncio.ensure_future(self._take())

    async def finish(self) -> bytes:
        """End the recording with its run and hand out its file, which is off the disk by then."""
        self.run_over = True
        self.end()
        assert self._content is not None
        if self._too_late:
            return b""
        try:
            async with asyncio.timeout_at(self._deadline):
                # Shielded, because a file that comes too late still has to leave the disk.
                return await asyncio.shield(self._content)
        except TimeoutError:
            LOG.warning("Timed out ending the network recording of a run in an open browser")
            # By the next call the browser can be with the next run, whose traffic a late file holds too.
            self._too_late = True
            return b""

    def _on_context_closed(self) -> None:
        self._context_closed.set()
        self.end()

    async def _take(self) -> bytes:
        try:
            har_id = await self._har_id
            if har_id in self._tracing._har_recorders:
                await self._tracing._export_har(har_id)
            else:
                # A closing context writes the file by itself.
                await asyncio.wait_for(self._context_closed.wait(), BROWSER_CONTEXT_CLOSE_TIMEOUT)
        except Exception as error:
            # The browser went away first, and then the driver has written the file.
            LOG.info("Network recording not exported", error_type=type(error).__name__)
        self._browser_context.remove_listener("close", self._on_context_closed)
        try:
            return await asyncio.to_thread(Path(self._path).read_bytes)
        except OSError:
            return b""
        finally:
            app.AGENT_FUNCTION.on_raw_har_read(self._path, None)


async def _record(browser_context: BrowserContext, artifacts: BrowserArtifacts, run_id: str) -> None:
    try:
        recording = artifacts._run_network_recordings[run_id] = RunNetworkRecording(browser_context)
        await recording.started()
    except TimeoutError:
        LOG.warning("The network recording of a run in an open browser starts late")
    except Exception as error:
        LOG.warning(
            "Could not start the network recording of a run in an open browser", error_type=type(error).__name__
        )


async def record_run_in_open_browser(browser_state: BrowserState, run_id: str, organization_id: str | None) -> None:
    """Record this run by itself: no context closes at its end, so nothing else would write its file."""
    browser_context, artifacts = browser_state.browser_context, browser_state.browser_artifacts
    running = artifacts._run_network_recordings.get(run_id)
    if browser_context is None or (running is not None and not running.run_over):
        return
    if BrowserContextFactory.records_har(organization_id):
        await _record(browser_context, artifacts, run_id)


async def continue_run_recordings(
    browser_context: BrowserContext, previous: BrowserArtifacts | None, artifacts: BrowserArtifacts
) -> None:
    """A rebuilt browser context has none of the recorders of the one before it."""
    recordings = dict(previous._run_network_recordings) if previous else {}
    # A run that is over still waits for its file.
    artifacts._run_network_recordings = {
        run_id: recording for run_id, recording in recordings.items() if recording.run_over
    }
    for run_id, recording in recordings.items():
        if not recording.run_over:
            await _record(browser_context, artifacts, run_id)


def run_recording(browser_state: BrowserState, run_id: str) -> RunNetworkRecording | None:
    recording = browser_state.browser_artifacts._run_network_recordings.get(run_id)
    return recording if isinstance(recording, RunNetworkRecording) else None


async def finish_run_recording(browser_state: BrowserState, run_id: str) -> None:
    recording = run_recording(browser_state, run_id)
    if recording is not None:
        await recording.finish()


def drop_run_recording(browser_state: BrowserState, run_id: str) -> None:
    recording = browser_state.browser_artifacts._run_network_recordings.pop(run_id, None)
    if isinstance(recording, RunNetworkRecording):
        recording.end()


def forget_finished_recording(browser_state: BrowserState, run_id: str) -> None:
    """Nobody fetches the file of a run without a task. It would stay in memory as long as the browser is open."""
    recordings = browser_state.browser_artifacts._run_network_recordings
    recording = recordings.get(run_id)
    # A later attempt of the run can already record under the same id.
    if isinstance(recording, RunNetworkRecording) and recording.run_over:
        del recordings[run_id]
