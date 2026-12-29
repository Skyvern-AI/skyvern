from __future__ import annotations

import asyncio
import os
from collections.abc import Collection, Iterable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast
from weakref import WeakKeyDictionary

from skyvern.forge.sdk.api.files import may_be_renamed, normalize_download_identity
from skyvern.forge.sdk.core.skyvern_context import _file_identity

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Download

DOWNLOAD_FAILURE_READ_TIMEOUT_SECONDS = 5.0


class SavedDownload(NamedTuple):
    path: Path
    identity: tuple[int, int, int, int]


class _NamedDownload(NamedTuple):
    browser_name: str
    suggested_name: str


_LISTENER_SAVES: WeakKeyDictionary[Download, asyncio.Task[SavedDownload | None]] = WeakKeyDictionary()
_NAMED_DOWNLOADS: WeakKeyDictionary[BrowserContext, dict[tuple[int, int, int, int], _NamedDownload]] = (
    WeakKeyDictionary()
)


def record_listener_save(download: Download, save: asyncio.Task[SavedDownload | None]) -> None:
    _LISTENER_SAVES[download] = save


def _listener_save_task(download: object) -> asyncio.Task[SavedDownload | None] | None:
    try:
        return _LISTENER_SAVES.get(cast("Download", download))
    except TypeError:
        return None


def listener_names_download(download: object, context: BrowserContext | None) -> bool:
    return _listener_save_task(download) is not None or (
        context is not None and native_downloads_for_context(context) is not None
    )


async def listener_saved_download(download: object, timeout_seconds: float) -> SavedDownload | None:
    task = _listener_save_task(download)
    if task is None:
        return None
    done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout_seconds))
    if not done or task.cancelled() or task.exception() is not None:
        return None
    return task.result()


def native_downloads_for_context(context: BrowserContext) -> NativeDownloads | None:
    observer = getattr(context, "_skyvern_native_downloads", None)
    return observer if isinstance(observer, NativeDownloads) else None


def record_named_download(context: BrowserContext, path: Path, *, browser_name: str, suggested_name: str) -> None:
    _NAMED_DOWNLOADS.setdefault(context, {})[_file_identity(str(path))] = _NamedDownload(browser_name, suggested_name)


def _named_download(path: str) -> _NamedDownload | None:
    with suppress(OSError):
        identity = _file_identity(path)
        return next((names[identity] for names in _NAMED_DOWNLOADS.values() if identity in names), None)
    return None


def suggested_download_name(path: str) -> str | None:
    """The browser's own suggestion for a file the download listener saved, None for any other file."""
    download = _named_download(path)
    return download.suggested_name if download is not None else None


def browser_saved_name(path: str) -> str | None:
    download = _named_download(path)
    return download.browser_name if download is not None else None


def download_identities(path: str, listed_as: str | None = None) -> set[str]:
    """Each path under which an earlier listing may have held the file at `path`."""
    listed = listed_as or path
    identities = {listed, normalize_download_identity(listed)}
    if browser_name := browser_saved_name(path):
        identities.add(os.path.join(os.path.dirname(path), browser_name))
    return identities


def new_downloads(paths: Iterable[str], baseline: Collection[str]) -> set[str]:
    """Return paths missing from `baseline` under both their current and browser-assigned names.
    A partial in `baseline` counts only by its normalized name."""
    return {path for path in paths if download_identities(path).isdisjoint(baseline)}


class NativeDownloadAttempt:
    def __init__(self, observer: NativeDownloads, task_id: str) -> None:
        self.observer = observer
        self.task_id = task_id
        self.pending: set[Download] = set()
        self.interrupted = 0
        self.cancelled_by_skyvern = 0
        self.closed = False

    def started(self, download: Download) -> None:
        if not self.closed:
            self.pending.add(download)

    def finished(self, download: Download, *, failed: bool = False, self_cancelled: bool = False) -> None:
        if self.closed or download not in self.pending:
            return
        self.pending.remove(download)
        if self_cancelled:
            self.cancelled_by_skyvern += 1
        elif failed:
            self.interrupted += 1

    def end(self) -> None:
        self.closed = True
        self.pending.clear()

    async def failed_and_quiescent(self) -> bool:
        if self.closed or self.pending or not (self.interrupted or self.cancelled_by_skyvern):
            return False
        return (
            await self.observer.quiescent() and not self.closed and not self.pending and self.observer.attempt is self
        )


class NativeDownloads:
    """Context-wide native download liveness from the Playwright Download handles the page listeners receive.

    Playwright reports downloads from no-opener tabs on the opener page, so these handles cover the context only when
    the listeners were registered before any page activity; otherwise the context stays uncovered.
    """

    def __init__(self, context: BrowserContext, download_dir: str | None, *, covered: bool) -> None:
        self.context = context
        self.download_dir = Path(download_dir).resolve() if download_dir is not None else None
        self.bound_dirs: tuple[Path, ...] = ()
        self._covered = covered
        self._pending: set[Download] = set()
        self.attempt: NativeDownloadAttempt | None = None
        context.on("close", self.invalidate)

    @classmethod
    def attach(
        cls, context: BrowserContext, *, before_activity: bool, download_dir: str | None = None
    ) -> NativeDownloads:
        return cls(context, download_dir, covered=before_activity)

    def invalidate(self, *_: object) -> None:
        self._covered = False
        if self.attempt is not None:
            self.attempt.end()

    def listeners_registered(self) -> None:
        self.context._skyvern_native_downloads = self  # type: ignore[attr-defined]
        if any(page.url != "about:blank" for page in self.context.pages):
            self.invalidate()

    def bound_to(self, download_dir: str) -> None:
        folder = Path(download_dir)
        if folder not in self.bound_dirs:
            self.bound_dirs = (*self.bound_dirs, folder)

    def locate(self, path: Path) -> Path:
        # The driver still reports the launch directory after a rebind.
        for folder in self.bound_dirs:
            candidate = folder / path.name
            if candidate.is_file():
                return candidate
        return path

    def may_rename(self, path: str) -> bool:
        return bool(self._pending) and browser_saved_name(path) is None and may_be_renamed(path)

    def started(self, download: Download) -> NativeDownloadAttempt | None:
        self._pending.add(download)
        attempt = self.attempt
        if attempt is not None:
            attempt.started(download)
        return attempt

    def finished(
        self,
        download: Download,
        attempt: NativeDownloadAttempt | None,
        *,
        failed: bool = False,
        self_cancelled: bool = False,
    ) -> None:
        self._pending.discard(download)
        if attempt is not None:
            attempt.finished(download, failed=failed, self_cancelled=self_cancelled)

    def begin_attempt(self, task_id: str) -> NativeDownloadAttempt:
        if self.attempt is not None:
            self.attempt.end()
        self.attempt = NativeDownloadAttempt(self, task_id)
        return self.attempt

    async def quiescent(self) -> bool:
        return self._covered and not self._pending
