"""Read a vendor-kept browser download back into a v3 complete_on_download block's run download directory.

A vendor session can keep the browser's own save while the out-of-band replay of the URL fails, so the
completion probe reads the provider copy and lets the existing finalize path judge what lands."""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Any, Protocol

import structlog

from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX
from skyvern.webeye.browser_artifacts import ActionDownloadObservation, ActionDownloadSource, HeldDownloadCopy
from skyvern.webeye.cdp_download_interceptor import next_download_candidate_handle

LOG = structlog.get_logger()

PROVIDER_BASELINE_TIMEOUT_SECONDS = 10.0
# The provider lists a file only once the browser finished saving it; a block's download_timeout, when
# set, replaces this per-download wait.
PROVIDER_DOWNLOAD_WAIT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 1.0
# Lets a downloadWillBegin raised by the action that just returned reach the monitor's counter.
EVENT_ADMISSION_GRACE_SECONDS = 0.25
# Give provider cleanup time to finish before a second cancellation interrupts it.
PROVIDER_POLL_CLEANUP_GRACE_SECONDS = 2.0


class _DownloadMonitor(Protocol):
    @property
    def browser_download_event_count(self) -> int: ...

    def has_pending_download_activity(self) -> bool: ...


def _download_monitor(browser_context: Any) -> _DownloadMonitor | None:
    # Attached dynamically to the Playwright context by the browser factory.
    monitor = getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context else None
    count = getattr(monitor, "browser_download_event_count", None)
    if not isinstance(count, int) or not callable(getattr(monitor, "has_pending_download_activity", None)):
        return None
    return monitor


def _completed_names(directory: Path) -> set[str]:
    # An empty placeholder is not a landed file: it must neither settle an owed read nor hide its later completion.
    try:
        entries = list(directory.iterdir())
    except OSError:
        return set()
    names = set()
    for entry in entries:
        if entry.name.endswith(BROWSER_DOWNLOADING_SUFFIX):
            continue
        try:
            if entry.is_file() and entry.stat().st_size > 0:
                names.add(entry.name)
        except OSError:
            continue
    return names


class ProviderDownloadRecovery:
    """One v3 block's provider read-back. The download probe awaits it serially, never concurrently."""

    def __init__(
        self,
        observation: ActionDownloadObservation,
        download_dir: Path,
        monitor: _DownloadMonitor | None,
        source_for_context: Callable[[Any], ActionDownloadSource | None] | None = None,
    ) -> None:
        self._observation: ActionDownloadObservation | None = observation
        self._source_for_context = source_for_context
        # Moves on when the browser context is replaced; a poll's hold callback carries the value it started under.
        self._binding = 0
        self._download_dir = download_dir
        self._monitor = monitor
        self._events_seen = monitor.browser_download_event_count if monitor is not None else 0
        self._local_seen = _completed_names(download_dir)
        self._owed_read = False
        # Monitor events up to here are accounted for by a landed file; the provider must not read them again.
        self._settled_events = 0
        # Provider copies whose bytes contradict their name, held for this block's finish selection by handle.
        self._held: dict[str, HeldDownloadCopy] = {}
        self._held_since_poll = False
        # Set while a finish selection can decide on held copies; without one a mismatched copy is discarded.
        self._selection_open = False
        # The provider read in flight, cancelled when its binding is retired so it cannot publish afterwards.
        self._poll_task: asyncio.Future[None] | None = None

    @classmethod
    async def begin(
        cls,
        source: ActionDownloadSource | None,
        *,
        download_dir: Path,
        browser_context: Any,
        deadline: float,
        source_for_context: Callable[[Any], ActionDownloadSource | None] | None = None,
    ) -> ProviderDownloadRecovery | None:
        """Freeze the provider baseline before the block acts, or ``None`` to leave every download path as is."""
        if source is None:
            return None
        try:
            observation = await source.begin_observation(deadline=deadline, destination_dir=download_dir)
        except Exception as exc:
            # A provider error can embed a secret-bearing presigned URL, so only its type is logged.
            LOG.warning("Task V3 provider download baseline unavailable", error_type=type(exc).__name__)
            return None
        if observation is None:
            return None
        return cls(observation, download_dir, _download_monitor(browser_context), source_for_context)

    async def recover(
        self,
        *,
        staged: Collection[str],
        timeout: float,
        should_cancel: Callable[[], Awaitable[bool]],
    ) -> bool:
        """Read back files a download the browser began left with the provider; True only when ``should_cancel``
        fired. An admitted download leaves a read owed until a file lands, and completion stays any-file."""
        if timeout <= 0:
            return False
        deadline = time.monotonic() + timeout
        # A read retired by a browser-context replacement stops at its next await and leaves the replacement's event
        # boundary, owed read and local baseline untouched.
        binding = self._binding
        monitor = self._monitor
        try:
            if self._local_delta(staged):
                self._settle_read()
                return False
            if monitor is None:
                # Nothing reports whether a download began, so read the provider once per probe.
                if await self._poll(deadline, should_cancel, staged):
                    return True
                if binding == self._binding and not self._took_hold():
                    self._log_read_back(staged)
                return False
            await asyncio.sleep(min(EVENT_ADMISSION_GRACE_SECONDS, max(0.0, deadline - time.monotonic())))
            if binding != self._binding:
                return False
            new_event = monitor.browser_download_event_count != self._events_seen
            if new_event:
                self._events_seen = monitor.browser_download_event_count
                self._owed_read = True
            if not self._owed_read:
                return False
            # The monitor's own capture (a replay that works) runs first; reading the provider while it
            # is still in flight could publish the same download twice.
            while monitor.has_pending_download_activity():
                if not new_event or time.monotonic() >= deadline:
                    return False
                if await should_cancel():
                    return True
                await asyncio.sleep(min(POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                if binding != self._binding:
                    return False
            while True:
                if self._local_delta(staged):
                    self._settle_read()
                    return False
                if self._observation is None:
                    # The browser context this read began in was replaced and the new one has no source to read.
                    return False
                if time.monotonic() >= deadline:
                    return False
                if await self._poll(deadline, should_cancel, staged):
                    return True
                if binding != self._binding:
                    return False
                # A held copy accounts for its download until the finish decides on it, so it is never read again.
                if self._took_hold() or self._log_read_back(staged):
                    self._settle_read()
                    return False
                if not new_event or time.monotonic() >= deadline:
                    return False
                if await should_cancel():
                    return True
                await asyncio.sleep(min(POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                if binding != self._binding:
                    return False
        finally:
            if binding == self._binding:
                self._local_seen = _completed_names(self._download_dir)

    def download_began(self) -> bool:
        """Whether the run's monitor reports a download the browser began since the last read. A read still owed from
        an earlier download is not one: it would end every later wait before its own download began."""
        return self._monitor is not None and self._monitor.browser_download_event_count != self._events_seen

    def open_selection(self) -> None:
        self._selection_open = True

    def held_copies(self) -> Mapping[str, HeldDownloadCopy]:
        self._drop_inactive()
        return dict(self._held)

    def resolve_held_copies(self, accepted: frozenset[str]) -> list[str]:
        """Publish the accepted held copies and discard the rest; one whose publication failed stays held for a retry."""
        self._drop_inactive()
        saved: list[str] = []
        for handle, copy in list(self._held.items()):
            if handle not in accepted:
                del self._held[handle]
                copy.discard()
            elif copy.publish():
                del self._held[handle]
                saved.append(handle)
            elif not copy.is_active():
                # Its run scope ended while it waited: publish discarded it, so it is no longer held.
                del self._held[handle]
        return saved

    def discard_held(self) -> None:
        held, self._held = self._held, {}
        for copy in held.values():
            copy.discard()

    def close(self) -> None:
        """Discard every copy still held and stop any read in flight: the block ended, so nothing it reads may land."""
        self._selection_open = False
        self._retire_poll()
        self.discard_held()

    async def rebind_context(self, browser_context: Any) -> None:
        """Retire the read bound to a replaced browser context, a poll still awaiting included, and observe the new
        context through its own source when it has one."""
        self._binding += 1
        binding = self._binding
        self._retire_poll()
        self.discard_held()
        self._observation = None
        self._monitor = _download_monitor(browser_context)
        source = self._source_for_context(browser_context) if self._source_for_context is not None else None
        if source is None or self._monitor is None:
            return
        try:
            observation = await source.begin_observation(
                deadline=time.monotonic() + PROVIDER_BASELINE_TIMEOUT_SECONDS, destination_dir=self._download_dir
            )
        except Exception as exc:
            # A provider error can embed a secret-bearing presigned URL, so only its type is logged.
            LOG.warning("Task V3 provider download baseline unavailable", error_type=type(exc).__name__)
            return
        if observation is None or binding != self._binding:
            return
        self._observation = observation
        self._events_seen = self._settled_events = self._monitor.browser_download_event_count
        self._owed_read = False
        self._local_seen = _completed_names(self._download_dir)

    def _retire_poll(self) -> None:
        # Cancelled before its next await resumes, so whatever it was reading is never promoted; the coroutine that
        # started it joins the cleanup.
        if self._poll_task is not None:
            self._poll_task.cancel()

    def _hold(self, binding: int, copy: HeldDownloadCopy) -> bool:
        if binding != self._binding or not self._selection_open or not copy.is_active():
            return False
        # A repeated click for a copy already held settles on it, keeping its handle.
        if all(held is not copy for held in self._held.values()):
            self._held[next_download_candidate_handle()] = copy
        self._held_since_poll = True
        return True

    def _drop_inactive(self) -> None:
        for handle, copy in list(self._held.items()):
            if not copy.is_active():
                del self._held[handle]
                copy.discard()

    def _took_hold(self) -> bool:
        took, self._held_since_poll = self._held_since_poll, False
        return took

    def _settle_read(self) -> None:
        # A file landed locally, so every event admitted so far is accounted for; a later probe must not
        # read one of them as new and publish the provider's copy of the same download beside it.
        self._owed_read = False
        if self._monitor is not None:
            self._events_seen = self._monitor.browser_download_event_count
            self._settled_events = self._events_seen

    def _log_read_back(self, staged: Collection[str]) -> bool:
        landed = self._local_delta(staged)
        if landed:
            LOG.info("Task V3 provider download read back", file_count=len(landed))
        return bool(landed)

    def _local_delta(self, staged: Collection[str]) -> set[str]:
        return _completed_names(self._download_dir) - self._local_seen - set(staged)

    async def _poll(
        self, deadline: float, should_cancel: Callable[[], Awaitable[bool]], staged: Collection[str]
    ) -> bool:
        # The provider honors this block's own view of landed files: staged inputs and already settled files
        # are not a download that completed during this read.
        if self._observation is None:
            return False
        poll = self._poll_task = asyncio.ensure_future(
            self._observation.poll_and_materialize(
                destination_dir=self._download_dir,
                deadline=deadline,
                is_new_output=lambda name: name not in self._local_seen and name not in staged,
                after_event=self._settled_events,
                # A mislabeled copy is held for this block's finish selection, never landed unselected, and only while
                # the browser context this read began in is still the block's.
                hold_mismatched=functools.partial(self._hold, self._binding),
            )
        )
        try:
            while True:
                remaining = deadline - time.monotonic()
                done, _ = await asyncio.wait({poll}, timeout=max(0.0, min(POLL_INTERVAL_SECONDS, remaining)))
                if poll in done or remaining <= 0:
                    return False
                if await should_cancel():
                    return True
        finally:
            await _join(poll)
            if self._poll_task is poll:
                self._poll_task = None


async def _join(poll: asyncio.Future[None]) -> None:
    """Cancel ``poll`` and wait for its cleanup before returning."""
    poll.cancel()
    cleanup_deadline = time.monotonic() + PROVIDER_POLL_CLEANUP_GRACE_SECONDS
    cleanup_grace_expired = False
    cancellation: asyncio.CancelledError | None = None
    while not poll.done():
        try:
            remaining = cleanup_deadline - time.monotonic()
            if cleanup_grace_expired:
                await asyncio.wait({poll}, timeout=POLL_INTERVAL_SECONDS)
            else:
                await asyncio.wait({poll}, timeout=max(0.0, remaining))
        except asyncio.CancelledError as caught:
            cancellation = caught
            if cleanup_grace_expired:
                poll.cancel()
        if not poll.done() and (cleanup_grace_expired or time.monotonic() >= cleanup_deadline):
            cleanup_grace_expired = True
            poll.cancel()
    if not poll.cancelled() and (exc := poll.exception()) is not None:
        # A provider error can embed a secret-bearing presigned URL, so only its type is logged.
        LOG.warning("Task V3 provider download poll failed", error_type=type(exc).__name__)
    if cancellation is not None:
        raise cancellation
