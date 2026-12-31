"""Worker-side CDP frame publisher for reused-CDP / remote browser contexts the in-process screencast cannot reach."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.api.files import get_skyvern_temp_dir

if TYPE_CHECKING:
    from playwright.async_api import CDPSession, Page

    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()

# ponytail: lifecycle I/O is rare; use per-key locks only if start/stop contention becomes measurable.
_ARTIFACT_OWNERS_LOCK = threading.Lock()
_ARTIFACT_OWNERS: dict[tuple[str, str], object] = {}
_blanking_tasks: set[asyncio.Task[None]] = set()


DEFAULT_CAPTURE_INTERVAL_SECONDS: float = 1.0

_TARGET_CLOSED_ERROR_TYPE = "TargetClosedError"
_TEARDOWN_ERROR_MESSAGES = (
    "Connection closed while reading from the driver",
    "Target page, context or browser has been closed",
)


def _is_cdp_session_teardown_error(exc: BaseException) -> bool:
    """True iff opening a CDP session failed because the browser/driver was tearing down.

    Matches ``TargetClosedError`` by type *name*, not identity: ``scripts/patch_browser.sh``
    rewrites ``playwright`` imports to ``patchright`` in every module except
    ``cloud/persistent_browsers``, so the two packages expose distinct ``TargetClosedError``
    classes and an ``isinstance`` check against either would miss the other. The driver-pipe
    drop surfaces as a base ``Error`` carrying a distinctive message, so it is matched on
    text. Anything else is treated as an unexpected failure worth a warning.
    """
    if type(exc).__name__ == _TARGET_CLOSED_ERROR_TYPE:
        return True
    message = str(exc)
    return any(needle in message for needle in _TEARDOWN_ERROR_MESSAGES)


def _write_frame_atomically(
    temp_dir: Path,
    stream_key: str,
    data: bytes,
    organization_id: str,
    owner: object,
) -> bool:
    """Atomically commit a frame only while this publisher still owns the stream key."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    target = temp_dir / stream_key
    tmp_fd, tmp_path = tempfile.mkstemp(dir=str(temp_dir), prefix=f".{stream_key}.", suffix=".tmp")
    fp_taken = False
    try:
        with os.fdopen(tmp_fd, "wb") as fp:
            fp_taken = True
            fp.write(data)
        with _ARTIFACT_OWNERS_LOCK:
            if _ARTIFACT_OWNERS.get((organization_id, stream_key)) is not owner:
                return False
            os.replace(tmp_path, target)
        tmp_path = None  # type: ignore[assignment]
        return True
    finally:
        if not fp_taken:
            try:
                os.close(tmp_fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class CDPFramePublisher:
    """Periodically publishes the active page's PNG to the streaming storage key.

    ``stream_key`` is the bare key the API-side WebSocket polls via
    ``StorageBase.get_streaming_file`` (e.g. ``"wr_123.png"``). CDP failures
    are tolerated; the loop continues. ``RealBrowserManager`` calls
    :meth:`start` after a working page exists and :meth:`stop` before closing
    the browser context.
    """

    def __init__(
        self,
        *,
        browser_state: BrowserState,
        stream_key: str,
        organization_id: str,
        capture_interval_seconds: float = DEFAULT_CAPTURE_INTERVAL_SECONDS,
    ) -> None:
        self._browser_state = browser_state
        self._stream_key = stream_key
        self._organization_id = organization_id
        self._capture_interval_seconds = max(capture_interval_seconds, 0.1)
        self._artifact_owner = object()

        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        self._cdp_session: CDPSession | None = None
        self._attached_page: Page | None = None
        # Whether an unexpected (non-teardown) session-open failure has already warned in
        # the current unhealthy streak. Re-armed by a successful attach so each streak
        # warns once instead of flooding warnings every tick.
        self._warned_unexpected_cdp_open_failure = False
        # Digest of the last frame whose write + upload both succeeded. Lets us
        # dedupe identical frames without losing a retry on transient upload
        # failure.
        self._last_published_digest: bytes | None = None
        # Warn once per publisher on unexpected gate errors so a miswired hook is
        # visible instead of silently reverting to unconditional publishing.
        self._warned_gate_failure = False

    @property
    def stream_key(self) -> str:
        return self._stream_key

    @property
    def browser_state(self) -> BrowserState:
        return self._browser_state

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Spawn the background publish loop. Idempotent."""
        if self.is_running:
            return
        # Written before publishing so display capture stays off this key until stop removes it.
        # A capture tick racing this first write may still publish one stray black frame.
        try:
            await asyncio.to_thread(
                _claim_remote_browser_artifacts,
                self._organization_id,
                self._stream_key,
                self._artifact_owner,
            )
        except OSError:
            LOG.warning(
                "Could not write the remote-browser sentinel; display capture may overwrite frames",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                exc_info=True,
            )
        self._stopped.clear()
        self._task = asyncio.create_task(self._run(), name=f"cdp-frame-publisher:{self._stream_key}")
        LOG.info(
            "CDP frame publisher started",
            stream_key=self._stream_key,
            organization_id=self._organization_id,
            interval_seconds=self._capture_interval_seconds,
        )

    async def stop(self) -> None:
        """Cancel the loop, detach CDP session, remove its artifacts, and reset state. Idempotent."""
        self._stopped.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._detach_cdp_session()
        self._last_published_digest = None
        owned = await asyncio.to_thread(
            _remove_owned_artifacts,
            self._organization_id,
            self._stream_key,
            self._artifact_owner,
        )
        if owned:
            await blank_last_frame(self._organization_id, self._stream_key)
        LOG.info(
            "CDP frame publisher stopped",
            stream_key=self._stream_key,
            organization_id=self._organization_id,
        )

    async def _run(self) -> None:
        try:
            while not self._stopped.is_set():
                # Self-terminate if the browser context is gone (persistent-session
                # handoff with ``close_browser_on_completion=False``, crash, or any
                # other path that drops the context without firing on-close).
                if not self._browser_state_is_connected():
                    LOG.info(
                        "CDP frame publisher self-terminating: browser context disconnected",
                        stream_key=self._stream_key,
                        organization_id=self._organization_id,
                    )
                    self._stopped.set()
                    await blank_last_frame(self._organization_id, self._stream_key)
                    break

                try:
                    await self._publish_one_frame()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOG.warning(
                        "CDP frame publish iteration failed",
                        stream_key=self._stream_key,
                        organization_id=self._organization_id,
                        exc_info=True,
                    )
                    await self._detach_cdp_session()

                try:
                    await asyncio.wait_for(self._stopped.wait(), timeout=self._capture_interval_seconds)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
        except asyncio.CancelledError:
            return

    def _browser_state_is_connected(self) -> bool:
        """Cheap, never-raises wrapper around ``BrowserState.is_connected``.

        A stale ``BrowserState`` whose underlying Playwright driver has gone
        away will report ``False`` here; we use it as the loop's keep-going
        signal so the publisher does not spin forever after teardown.
        """
        try:
            return bool(self._browser_state.is_connected())
        except Exception:
            return False

    async def _publish_one_frame(self) -> None:
        # Gate before capture: skipping the CDP screenshot saves browser CPU, not
        # just the upload. Fail-open — a broken gate must not blank the live view.
        if not await self._viewer_wants_frames():
            return
        page = await self._browser_state.get_working_page()
        if page is None:
            return

        if page is not self._attached_page or self._cdp_session is None:
            await self._detach_cdp_session()
            try:
                self._cdp_session = await page.context.new_cdp_session(page)
            except Exception as exc:
                self._cdp_session = None
                self._attached_page = None
                self._log_cdp_open_failure(exc)
                return
            self._attached_page = page
            self._warned_unexpected_cdp_open_failure = False
            self._last_published_digest = None
            LOG.info(
                "CDP frame publisher attached to page",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                page_url=getattr(page, "url", ""),
            )

        try:
            result = await self._cdp_session.send(
                "Page.captureScreenshot",
                {
                    "format": "png",
                    "captureBeyondViewport": False,
                },
            )
        except Exception:
            # Transient failure (target detached, navigation in progress, etc.).
            # Reattach on the next tick; logged at debug so a misbehaving remote
            # CDP doesn't flood the warning stream at 1 FPS.
            LOG.debug(
                "Page.captureScreenshot failed; will reattach next tick",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                exc_info=True,
            )
            await self._detach_cdp_session()
            return

        encoded = result.get("data", "") if isinstance(result, dict) else ""
        if not encoded:
            return
        try:
            data = base64.b64decode(encoded, validate=False)
        except (binascii.Error, ValueError):
            return
        if not data:
            return

        # Content-addressable dedupe hash (not a security boundary); SHA-256
        # to satisfy security scanners that block SHA-1.
        digest = hashlib.sha256(data).digest()
        if digest == self._last_published_digest:
            return

        write_ok = await self._write_frame(data)
        if write_ok:
            # Dedupe only after both local write and upload succeed, so a
            # transient upload failure retries instead of getting deduped away.
            self._last_published_digest = digest

    async def _viewer_wants_frames(self) -> bool:
        try:
            return bool(
                await app.AGENT_FUNCTION.should_publish_streaming_frame(self._organization_id, self._stream_key)
            )
        except Exception:
            if not self._warned_gate_failure:
                self._warned_gate_failure = True
                LOG.warning(
                    "Streaming gate check failed; publishing unconditionally",
                    stream_key=self._stream_key,
                    organization_id=self._organization_id,
                    exc_info=True,
                )
            return True

    def _log_cdp_open_failure(self, exc: BaseException) -> None:
        """Log a ``new_cdp_session`` failure at the severity its cause warrants.

        A teardown race (target/context/browser closed, or the driver pipe dropped) is the
        expected, benign case and stays at debug. Any other failure -- e.g. a browser/CDP/
        proxy incompatibility while the page is still live -- stays at warning so a
        persistently blank live stream remains explainable, but only the first occurrence
        per unhealthy streak warns; subsequent failures in the same unhealthy streak drop to
        debug so a stuck publisher cannot flood warning ingestion at the ~1 Hz capture cadence.
        """
        if _is_cdp_session_teardown_error(exc) or self._warned_unexpected_cdp_open_failure:
            LOG.debug(
                "Could not open CDP session for frame publishing",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                exc_info=True,
            )
            return
        self._warned_unexpected_cdp_open_failure = True
        LOG.warning(
            "Could not open CDP session for frame publishing",
            stream_key=self._stream_key,
            organization_id=self._organization_id,
            exc_info=True,
        )

    async def _write_frame(self, data: bytes) -> bool:
        """Persist one frame; True iff the local write and a real (non-gated) upload both succeeded."""
        temp_dir = Path(get_skyvern_temp_dir()) / self._organization_id
        try:
            # Blocking I/O runs on a worker thread so a large flush does not
            # stall the event loop shared with other publishers / agent work.
            write_task = asyncio.create_task(
                asyncio.to_thread(
                    _write_frame_atomically,
                    temp_dir,
                    self._stream_key,
                    data,
                    self._organization_id,
                    self._artifact_owner,
                )
            )
            try:
                write_committed = await asyncio.shield(write_task)
            except asyncio.CancelledError:
                # Cancellation does not stop a worker thread; finish the write before stop() removes it.
                await asyncio.gather(write_task, return_exceptions=True)
                raise
        except OSError:
            LOG.warning(
                "Failed to write streaming frame to disk",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                exc_info=True,
            )
            return False
        if not write_committed:
            return False

        # Local-disk storage reads the temp file directly; remote object-storage
        # backends need an explicit upload.
        try:
            upload_result = await app.STORAGE.save_streaming_file(self._organization_id, self._stream_key)
        except Exception:
            LOG.debug(
                "save_streaming_file failed; will retry on next iteration",
                stream_key=self._stream_key,
                organization_id=self._organization_id,
                exc_info=True,
            )
            return False
        # A gate skip (False) is a normal no-viewer outcome, not a failure: don't advance the
        # dedupe digest, or an unchanged page could be suppressed when a viewer later attaches.
        if upload_result is False:
            return False
        return True

    async def _detach_cdp_session(self) -> None:
        session = self._cdp_session
        self._cdp_session = None
        self._attached_page = None
        if session is None:
            return
        try:
            await session.detach()
        except Exception:
            pass


class HeldFrameSink:
    """Publishes frames its caller already holds (no page to screencast) to a stream key; ``close`` removes them."""

    def __init__(self, organization_id: str, stream_key: str) -> None:
        self._organization_id = organization_id
        self._stream_key = stream_key
        self._owner = object()
        _claim_remote_browser_artifacts(organization_id, stream_key, self._owner)

    async def publish(self, data: bytes) -> bool:
        temp_dir = Path(get_skyvern_temp_dir()) / self._organization_id
        written = await asyncio.to_thread(
            _write_frame_atomically, temp_dir, self._stream_key, data, self._organization_id, self._owner
        )
        if not written:
            return False
        return await app.STORAGE.save_streaming_file(self._organization_id, self._stream_key) is not False

    def close(self) -> None:
        if _remove_owned_artifacts(self._organization_id, self._stream_key, self._owner):
            _start_blanking(self._organization_id, self._stream_key)


async def blank_last_frame(organization_id: str, stream_key: str) -> None:
    """Call it when a run's last writer has stopped: where no recording is stored, the last live picture goes too."""
    blanking = _start_blanking(organization_id, stream_key)
    if blanking is not None:
        await asyncio.shield(blanking)  # A worker can cancel a run again while the run ends.


def _start_blanking(organization_id: str, stream_key: str) -> asyncio.Task[None] | None:
    if app.AGENT_FUNCTION.may_record_runs(organization_id):
        return None
    task = asyncio.create_task(_blank(organization_id, stream_key))
    _blanking_tasks.add(task)
    task.add_done_callback(_blanking_tasks.discard)
    return task


async def _blank(organization_id: str, stream_key: str) -> None:
    try:
        await app.STORAGE.blank_streaming_file(organization_id, stream_key)
    except Exception:
        LOG.warning(
            "Could not blank the last live picture",
            stream_key=stream_key,
            organization_id=organization_id,
            exc_info=True,
        )


REMOTE_BROWSER_SENTINEL_SUFFIX = ".remote"


def remote_browser_sentinel_path(organization_id: str, stream_key: str) -> Path:
    """Marks the stream key as fed by a remote browser, so display-capture workers skip it."""
    return Path(get_skyvern_temp_dir()) / organization_id / f"{stream_key}{REMOTE_BROWSER_SENTINEL_SUFFIX}"


def _touch_remote_browser_sentinel(organization_id: str, stream_key: str) -> None:
    path = remote_browser_sentinel_path(organization_id, stream_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _claim_remote_browser_artifacts(organization_id: str, stream_key: str, owner: object) -> None:
    with _ARTIFACT_OWNERS_LOCK:
        _ARTIFACT_OWNERS[(organization_id, stream_key)] = owner
        _touch_remote_browser_sentinel(organization_id, stream_key)


def _remove_owned_artifacts(organization_id: str, stream_key: str, owner: object) -> bool:
    """Whether ``owner`` still held the key, so that nobody else feeds it now."""
    with _ARTIFACT_OWNERS_LOCK:
        owner_key = (organization_id, stream_key)
        if _ARTIFACT_OWNERS.get(owner_key) is not owner:
            return False
        _ARTIFACT_OWNERS.pop(owner_key)
        artifact_dir = Path(get_skyvern_temp_dir()) / organization_id
        owned_artifact_paths = (
            artifact_dir / stream_key,
            remote_browser_sentinel_path(organization_id, stream_key),
        )
        for artifact_path in owned_artifact_paths:
            try:
                artifact_path.unlink(missing_ok=True)
            except OSError:
                LOG.warning(
                    "Could not remove CDP frame publisher artifact",
                    artifact_path=str(artifact_path),
                    stream_key=stream_key,
                    organization_id=organization_id,
                    exc_info=True,
                )
        return True


def stream_key_for_workflow_run(workflow_run_id: str) -> str:
    return f"{workflow_run_id}.png"


def stream_key_for_task(task_id: str) -> str:
    return f"{task_id}.png"
