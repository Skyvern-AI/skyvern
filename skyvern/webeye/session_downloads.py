"""What a run can see of the downloads its browser session has begun and not yet stored."""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from skyvern.exceptions import SessionDownloadNotSaved, SessionDownloadRefused
from skyvern.forge import app

LOG = structlog.get_logger()


@dataclass(frozen=True)
class SessionDownload:
    download_id: str
    filename: str
    seconds: int
    # Bytes arrived, or were saved, within the last few seconds.
    growing: bool
    # Why the session refused the file, as a sentence for the customer.
    refusal: str | None = None
    # The limit is known, and the same file passes it on every attempt.
    refusal_repeats: bool = False
    # How much of an unfinished file has arrived, such as "3.2 GB"; None when unknown.
    received: str | None = None

    @property
    def refusal_error(self) -> SessionDownloadRefused | SessionDownloadNotSaved | None:
        if self.refusal is None:
            return None
        return (SessionDownloadRefused if self.refusal_repeats else SessionDownloadNotSaved)(self.refusal)

    @property
    def unfinished_reason(self) -> str:
        received = f" ({self.received} had arrived)" if self.received else ""
        return (
            f"The file {self.filename} was still being downloaded or saved after {self.seconds} seconds{received}, so it "
            "is not available yet. A higher download timeout on this step gives the file more time."
        )


class SessionDownloadWatch:
    """The downloads a session began after `start`. A lookup that fails repeats the last reading."""

    def __init__(self, organization_id: str, browser_session_id: str, run_id: str) -> None:
        self._scope = (organization_id, browser_session_id, run_id)
        self._baseline: frozenset[str] | None = None
        self._last: list[SessionDownload] = []
        # Downloads a wait already spent its whole timeout on, so later waits do not spend it again.
        self.waited_out: set[str] = set()
        # Every download a reading listed, also one that has stalled.
        self.seen: set[str] = set()
        # The sentences tool results reported, by kind and download, so each fact reaches the model once.
        self.told: dict[str, str] = {}
        # The sentences in the result of the call in progress. They become told once that call returns its result.
        self.reporting: dict[str, str] = {}

    async def start(self) -> None:
        await self.read()

    async def read(self) -> list[SessionDownload]:
        organization_id, browser_session_id, run_id = self._scope
        try:
            downloads = await app.AGENT_FUNCTION.session_downloads(
                organization_id=organization_id, browser_session_id=browser_session_id, run_id=run_id
            )
        except Exception as exc:
            LOG.warning(
                "Could not read the browser session's unfinished downloads",
                browser_session_id=browser_session_id,
                error_type=type(exc).__name__,
            )
            return self._last
        if self._baseline is None:
            self._baseline = frozenset(download.download_id for download in downloads)
        self.seen.update(download.download_id for download in downloads)
        self._last = [download for download in downloads if download.download_id not in self._baseline]
        return self._last

    async def awaited(self) -> list[SessionDownload]:
        return [d for d in await self.read() if d.growing and d.download_id not in self.waited_out]
