"""What a browser did with downloads since the last tool result that reported on it."""

from __future__ import annotations

import weakref
from typing import NotRequired, TypedDict

from playwright.async_api import BrowserContext

from skyvern.webeye.cdp_download_interceptor import DownloadTally, download_tally_for_context, unsaved_downloads_since


class ReportedBrowserDownloads(TypedDict):
    saved: int
    not_saved: NotRequired[dict[str, int]]
    in_progress: bool


# The tally each browser's results have reported up to. Keyed by the browser context, not held on the per-turn chat
# context: a context kept across turns keeps its place, and a reconnected one starts over with its new interceptor.
_REPORTED_TALLIES: weakref.WeakKeyDictionary[BrowserContext, DownloadTally] = weakref.WeakKeyDictionary()


def start_reporting_downloads(browser_context: BrowserContext | None) -> None:
    """Counts a browser's downloads from the first time a chat attaches to it, so what it did before is not reported
    as new."""
    now = download_tally_for_context(browser_context)
    if browser_context is not None and now is not None and browser_context not in _REPORTED_TALLIES:
        _REPORTED_TALLIES[browser_context] = now


def take_browser_downloads(
    browser_context: BrowserContext,
) -> tuple[ReportedBrowserDownloads, DownloadTally | None] | None:
    """The downloads to report and the tally to give back to ``restore_browser_downloads`` if they go unreported, or
    None when there is nothing to say."""
    now = download_tally_for_context(browser_context)
    if now is None:
        return None
    before = _REPORTED_TALLIES.get(browser_context)
    base = before if before is not None and before.generation == now.generation else None
    seen = base.unsolicited_failures if base is not None else {}
    not_saved = unsaved_downloads_since(base, now)
    # unsaved_downloads_since leaves limit refusals to Task V3's own report; these results have no other report of them.
    for reason, total in now.unsolicited_failures.items():
        if reason.endswith("_limit") and total > seen.get(reason, 0):
            not_saved[reason] = total - seen.get(reason, 0)
    saved = max(now.saved - (base.saved if base is not None else 0), 0)
    if not saved and not not_saved and not now.downloading:
        return None
    reported = ReportedBrowserDownloads(saved=saved, in_progress=now.downloading)
    if not_saved:
        reported["not_saved"] = not_saved
    _REPORTED_TALLIES[browser_context] = now
    return reported, before


def restore_browser_downloads(browser_context: BrowserContext, before: DownloadTally | None) -> None:
    # ponytail: puts back the whole tally, so a result that reported in between is counted again. Subtract this
    # hold's own counts instead if overlapping calls on one browser ever make that visible.
    if before is None:
        _REPORTED_TALLIES.pop(browser_context, None)
    else:
        _REPORTED_TALLIES[browser_context] = before
