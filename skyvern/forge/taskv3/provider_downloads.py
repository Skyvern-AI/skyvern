"""Read a vendor-kept browser download back into a v3 complete_on_download block's run download directory.

A vendor session can keep the browser's own save while the out-of-band replay of the URL fails, so the
completion probe reads the provider copy and lets the existing finalize path judge what lands."""

from __future__ import annotations

import asyncio
import filecmp
import functools
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

import structlog

from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX
from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.browser_artifacts import ActionDownloadObservation, ActionDownloadSource, HeldDownloadCopy
from skyvern.webeye.cdp_download_interceptor import (
    BrowserDownload,
    DownloadTally,
    bounded_download_name,
    next_download_candidate_handle,
    unnumbered_download_name,
)

LOG = structlog.get_logger()

PROVIDER_BASELINE_TIMEOUT_SECONDS = 10.0
# The provider lists a file only once the browser finished saving it; a block's download_timeout, when
# set, replaces this per-download wait.
PROVIDER_DOWNLOAD_WAIT_SECONDS = 30.0
# How long the records of a name can still follow the first of them that a read finds.
PROVIDER_LISTING_GRACE_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 1.0
# Lets a downloadWillBegin raised by the action that just returned reach the monitor's counter.
EVENT_ADMISSION_GRACE_SECONDS = 0.25
# Give provider cleanup time to finish before a second cancellation interrupts it.
PROVIDER_POLL_CLEANUP_GRACE_SECONDS = 2.0


class _DownloadMonitor(Protocol):
    @property
    def browser_download_event_count(self) -> int: ...

    def has_pending_download_activity(self) -> bool: ...

    def browser_downloads_since(self, event: int) -> tuple[BrowserDownload, ...]: ...

    def record_browser_download_file(self, event: int, file: str, *, new: bool) -> None: ...

    def record_unmatched_repeat(
        self, event: int, files: tuple[str, ...], *, settled: bool, unread: bool = False
    ) -> None: ...

    def download_tally(self) -> DownloadTally: ...

    @property
    def numbered_download_names(self) -> frozenset[str]: ...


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


def _base_names(downloads: Iterable[BrowserDownload]) -> Counter[str]:
    return Counter(unnumbered_download_name(download.name) for download in downloads)


class ProviderDownloadRecovery:
    """One v3 block's provider read-back, which the download probe awaits serially, never concurrently. A download is
    owed while its browser event has no file of this block and the provider can still list a record of its name."""

    def __init__(
        self,
        observation: ActionDownloadObservation,
        download_dir: Path,
        monitor: _DownloadMonitor | None,
        source_for_context: Callable[[Any], ActionDownloadSource | None] | None = None,
        own_files: Collection[str] = (),
    ) -> None:
        self._observation: ActionDownloadObservation | None = observation
        self._source_for_context = source_for_context
        # Moves on when the browser context is replaced; a poll's hold callback carries the value it started under.
        self._binding = 0
        self._download_dir = download_dir
        self._monitor = monitor
        self._events_seen = monitor.browser_download_event_count if monitor is not None else 0
        self._local_seen = _completed_names(download_dir)
        # Every file already here that the block's own start URL did not download is an earlier block's.
        self._earlier_files = self._local_seen - set(own_files)
        self._staged: frozenset[str] = frozenset()
        # Downloads begun up to here are not looked up: they came before this block or its current browser context.
        self._event_floor = self._events_seen
        # The downloads of replaced browser contexts: each name, and the file with its bytes when it was not lost.
        self._replaced: list[tuple[str, str | None]] = []
        # How many downloads of each unnumbered name came before the ones looked up now. A provider can list their records
        # late, and no record says whose it is, so each is waited for even when it is already in the baseline.
        before = monitor.browser_downloads_since(0) if monitor is not None else ()
        unmatched = self._local_seen - {download.file for download in before}
        self._expected_before = _base_names(before) + Counter(unnumbered_download_name(name) for name in unmatched)
        # How many provider records were fetched for each unnumbered name.
        self._fetched: Counter[str] = Counter()
        # The record each file read back was listed as.
        self._read_back: dict[str, str] = {}
        # Downloads whose file this read-back chose; with several lost at once it can be another one's.
        self._settled_here: set[int] = set()
        # The files that hold the bytes of each unnumbered name's records since those records were last all in.
        self._unclaimed: dict[str, set[str]] = {}
        # The last download of each unnumbered name when they were.
        self._all_in_at: Counter[str] = Counter()
        # The unnumbered names of which this probe read a record.
        self._names_read: set[str] = set()
        # How many records of each unnumbered name the last complete listing had that are still unread.
        self._unread: Counter[str] = Counter()
        # Every record read of each unnumbered name: the last download begun by then, the file that holds its bytes, and
        # whether the record brought that file.
        self._reads: dict[str, list[tuple[int, str, bool]]] = {}
        # Lost downloads still owed that the model was told of, each with what it was told.
        self._told_open: set[tuple[int, tuple[str, ...], bool]] = set()
        # Monitor events up to here are accounted for; the provider is not read again for them.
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
        own_files: Callable[[], Collection[str]] | None = None,
    ) -> ProviderDownloadRecovery | None:
        """Freeze the provider baseline before the block acts, or ``None`` to leave every download path as is.
        ``own_files`` names the files already landed that are this block's, read once the baseline is in."""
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
        return cls(
            observation,
            download_dir,
            _download_monitor(browser_context),
            source_for_context,
            own_files() if own_files is not None else (),
        )

    async def recover(
        self,
        *,
        staged: Collection[str],
        timeout: float,
        should_cancel: Callable[[], Awaitable[bool]],
    ) -> bool:
        """Read back files a download the browser began left with the provider; True only when ``should_cancel``
        fired. An admitted download leaves a read owed until its own file lands, and completion stays any-file."""
        if timeout <= 0:
            return False
        began = time.monotonic()
        deadline = began + timeout
        # A read retired by a browser-context replacement stops at its next await and leaves the replacement's event
        # boundary, owed read and local baseline untouched.
        binding = self._binding
        monitor = self._monitor
        self._staged = frozenset(staged)
        self._names_read.clear()
        events_before = self._events_seen
        asked_for_new = False
        try:
            if self._local_delta(staged) and not self._owed():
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
            if not self._owed():
                self._settle_read()
                return False
            # The monitor's own capture (a replay that works) runs first; reading the provider while it
            # is still in flight could publish the same download twice.
            landed = self._local_delta(staged)
            while monitor.has_pending_download_activity():
                if landed or not new_event or time.monotonic() >= deadline:
                    return False
                if await should_cancel():
                    return True
                await asyncio.sleep(min(POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                if binding != self._binding:
                    return False
            while True:
                if just_landed := self._local_delta(staged):
                    # A file that landed can complete the block, so another is not waited for as long as a
                    # download_timeout can be.
                    deadline = min(deadline, time.monotonic() + PROVIDER_DOWNLOAD_WAIT_SECONDS)
                    self._local_seen |= just_landed
                owed = self._owed()
                if not owed:
                    self._settle_read()
                    return False
                if self._observation is None:
                    # The browser context this read began in was replaced and the new one has no source to read.
                    return False
                if time.monotonic() >= deadline:
                    return False
                asked_for_new = new_event
                if await self._poll(deadline, should_cancel, staged):
                    return True
                if binding != self._binding:
                    return False
                # A held copy accounts for its download until the finish decides on it, so it is never read again.
                if self._took_hold():
                    self._settle_read()
                    return False
                read_back = self._log_read_back(staged)
                if not (owed := self._owed()):
                    continue
                if read_back and self._names_read - self._download_names().keys():
                    # The provider gave the file a name that no download has, so nothing can tell that it is not the one.
                    return False
                if {unnumbered_download_name(download.name) for download in owed} <= self._names_read:
                    deadline = min(deadline, time.monotonic() + PROVIDER_LISTING_GRACE_SECONDS)
                # Only a download begun since the last probe is waited for; one owed from earlier is read once.
                if owed[-1].event <= events_before:
                    return False
                if await should_cancel():
                    return True
                await asyncio.sleep(min(POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                if binding != self._binding:
                    return False
        finally:
            if binding == self._binding:
                self._local_seen = _completed_names(self._download_dir)
                self._tell_open()
                if asked_for_new:
                    with contained_effect("provider read"):
                        LOG.info(
                            "Task V3 provider read ended",
                            seconds=round(time.monotonic() - began, 1),
                            names_read=len(self._names_read),
                            downloads_missing=len(self._owed()),
                        )

    def download_lost(self) -> bool:
        """Whether a download the browser began since the last read ended with no file of this block. One still owed
        from before that read is not counted: it would end every later wait before its own download began."""
        return (
            self._monitor is not None
            and any(download.event > self._events_seen for download in self._owed())
            and not self._monitor.download_tally().downloading
        )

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
        self._retire_downloads()
        replaced, self._monitor = self._monitor, _download_monitor(browser_context)
        if self._monitor is not None and self._monitor is not replaced:
            self._expected_before += _base_names(self._monitor.browser_downloads_since(0))
        self._event_floor = self._monitor.browser_download_event_count if self._monitor is not None else 0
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
        self._retire_downloads()
        self._fetched.clear()
        self._unclaimed.clear()
        self._reads.clear()
        self._unread.clear()
        self._all_in_at.clear()
        self._events_seen = self._settled_events = self._event_floor = self._monitor.browser_download_event_count
        self._local_seen = _completed_names(self._download_dir)

    def _retire_downloads(self) -> None:
        self._expected_before += _base_names(self._downloads())
        self._replaced = self._named_downloads()
        self._settled_here.clear()
        self._told_open.clear()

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

    def _downloads(self) -> tuple[BrowserDownload, ...]:
        return self._monitor.browser_downloads_since(self._event_floor) if self._monitor is not None else ()

    def _not_ours(self) -> set[str | None]:
        return {None, *self._earlier_files, *self._staged}

    def _owed(self) -> list[BrowserDownload]:
        not_ours = self._not_ours()
        lost = [d for d in self._downloads() if d.event > self._settled_events and d.file in not_ours]
        names = self._download_names() if lost else Counter()
        return [download for download in lost if not self._all_listed(download.name, names)]

    def _all_listed(self, name: str, names: Counter[str]) -> bool:
        """Whether every download of this name has its record in. Until then a record can be a saved download's, whose
        document the site built anew for the monitor's own request, so none settles a lost one."""
        name = unnumbered_download_name(name)
        return self._fetched[name] >= names[name]

    def _download_names(self) -> Counter[str]:
        """How many records of each unnumbered name the provider can still list, those fetched already included."""
        return self._expected_before + _base_names(self._downloads())

    def _named_downloads(self) -> list[tuple[str, str | None]]:
        not_ours = self._not_ours()
        return self._replaced + [
            (
                download.name,
                None if download.event in self._settled_here or download.file in not_ours else download.file,
            )
            for download in self._downloads()
        ]

    def _names_by_file(self) -> dict[str, set[str]]:
        """The names the browser gave each file of this block; none when a file read back can be several downloads'."""
        saved = _completed_names(self._download_dir) - self._earlier_files - self._staged
        numbered = self._monitor.numbered_download_names if self._monitor is not None else frozenset()
        names: dict[str, set[str]] = {file: set() for file in saved}
        for name, held in self._named_downloads():
            if held in names:
                names[held].add(name)
        for file in saved:
            if (record := self._read_back.get(file)) is not None:
                # A provider numbers its records, so only a name without a number says whose record it was.
                if bounded_download_name(record) == unnumbered_download_name(record):
                    names[file].add(record)
            elif not names[file]:
                names[file].add(unnumbered_download_name(file, saved - {file}) if file in numbered else file)
        return names

    def _already_saved(self, record: str, copy: Path) -> bool:
        """Whether to drop this copy: the block has its bytes under every name whose download it can be. While one is
        missing it is kept, up to one file of the same bytes per name, and always when it has the missing name itself."""
        record_name, base = bounded_download_name(record), unnumbered_download_name(record)
        files = {
            file: names
            for file, names in self._names_by_file().items()
            if base in {unnumbered_download_name(name) for name in names or {file}}
        }
        lost = {
            name for name, file in self._named_downloads() if file is None and unnumbered_download_name(name) == base
        }
        every = lost.union(*files.values())
        possible = {base} & every if record_name == base else every
        equal = [file for file in sorted(files) if filecmp.cmp(self._download_dir / file, copy, shallow=False)]
        missing = (possible or every) & lost - set().union(*(files[file] for file in equal))
        missing_itself = record_name in missing and all(self._read_back.get(file) != record for file in equal)
        if not equal or missing_itself or (missing and len(equal) < len(every)):
            return False
        file = next((file for file in equal if files[file] & possible), equal[0])
        self._count_record(record, file, new=False)
        event = next((download.event for download in self._downloads() if download.file == file), None)
        LOG.info("Task V3 provider copy is already saved", download_event=event)
        return True

    def _missing_names(self) -> set[str]:
        lost = {name for name, file in self._named_downloads() if file is None}
        return lost.difference(*self._names_by_file().values())

    def _on_saved(self, record: str, file: Path) -> None:
        self._read_back[file.name] = record
        self._count_record(record, file.name, new=True)

    def _count_record(self, record: str, file: str, *, new: bool) -> None:
        name = unnumbered_download_name(record)
        lost = {download.event for download in self._owed() if unnumbered_download_name(download.name) == name}
        earlier = {
            other
            for other in self._earlier_files & _completed_names(self._download_dir)
            if filecmp.cmp(self._download_dir / file, self._download_dir / other, shallow=False)
        }
        # This block has its own copy of those now, so a download the monitor matched to one of them is not lost.
        self._earlier_files -= earlier
        self._names_read.add(name)
        self._unread[name] -= 1
        begun = self._monitor.browser_download_event_count if self._monitor is not None else 0
        self._reads.setdefault(name, []).append((begun, file, new))
        if earlier:
            # It can be an earlier block's record, listed late, so it does not count for this block's downloads.
            return
        self._fetched[name] += 1
        self._unclaimed.setdefault(name, set()).add(file)
        if self._monitor is not None and self._all_listed(name, self._download_names()):
            self._settle_lost(name, lost, self._monitor)

    def _settle_lost(self, name: str, lost: set[int], monitor: _DownloadMonitor) -> None:
        """Tell the monitor which file the last lost download can be. No record says whose it is, and a saved file can
        hold other bytes than its browser download, so only records that all match one file name that file."""
        files = self._unclaimed.pop(name)
        begun = {download.event for download in self._downloads() if unnumbered_download_name(download.name) == name}
        lost = {event for event in lost if event > self._all_in_at[name]}
        self._all_in_at[name] = max(begun, default=self._all_in_at[name])
        if not lost:
            return
        event = max(lost)
        # A file that was new in an earlier step is not new for a download that began after it.
        new = any(new for begun_by, _, new in self._reads[name] if begun_by >= event)
        if len(files) == 1:
            self._settled_here.add(event)
            monitor.record_browser_download_file(event, *files, new=new)
        elif not new:
            monitor.record_unmatched_repeat(event, tuple(sorted(files)), settled=True)

    def _tell_open(self) -> None:
        """For the last lost download of a name that stays owed, tell which files the copies read since it began are
        identical to, unless one was a new file, which is told by itself. Also tell that a listed copy was not read."""
        if self._monitor is None:
            return
        last_lost = {unnumbered_download_name(download.name): download.event for download in self._owed()}
        for name, event in last_lost.items():
            read = [(file, new) for begun, file, new in self._reads.get(name, ()) if begun >= event]
            unread = self._unread[name] > 0
            files = () if any(new for _, new in read) else tuple(sorted({file for file, _ in read}))
            if not (files or unread) or (event, files, unread) in self._told_open:
                continue
            self._told_open.add((event, files, unread))
            self._monitor.record_unmatched_repeat(event, files, settled=False, unread=unread)

    def _settle_read(self) -> None:
        # Every event admitted so far is accounted for; a later probe must not read one of them as new and publish
        # the provider's copy beside the file the block already has.
        if self._monitor is not None:
            self._events_seen = self._monitor.browser_download_event_count
            self._settled_events = self._events_seen

    def _log_read_back(self, staged: Collection[str]) -> bool:
        landed = self._local_delta(staged)
        if landed:
            events = [download.event for download in self._downloads() if download.file in landed]
            LOG.info("Task V3 provider download read back", file_count=len(landed), download_events=events)
        return bool(landed)

    def _local_delta(self, staged: Collection[str]) -> set[str]:
        return _completed_names(self._download_dir) - self._local_seen - set(staged)

    async def _poll(
        self, deadline: float, should_cancel: Callable[[], Awaitable[bool]], staged: Collection[str]
    ) -> bool:
        if self._observation is None:
            return False
        missing = self._missing_names()

        def on_listed(records: list[str]) -> None:
            self._unread = Counter(unnumbered_download_name(record) for record in records)

        poll = self._poll_task = asyncio.ensure_future(
            self._observation.poll_and_materialize(
                destination_dir=self._download_dir,
                deadline=deadline,
                # A mislabeled copy is held for this block's finish selection, never landed unselected, and only while
                # the browser context this read began in is still the block's.
                hold_mismatched=functools.partial(self._hold, self._binding),
                # Read first, so that a record whose number can mean several downloads finds the clear ones saved.
                reads_first=lambda record: bounded_download_name(record) in missing,
                on_listed=on_listed,
                already_saved=self._already_saved,
                on_saved=self._on_saved,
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
