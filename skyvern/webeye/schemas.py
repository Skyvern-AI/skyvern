from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Literal

import structlog
from fastapi import HTTPException, status
from pydantic import BaseModel, Field

from skyvern.config import settings
from skyvern.constants import GET_DOWNLOADED_FILES_TIMEOUT
from skyvern.forge import app
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.base import BaseStorage, BrowserSessionArtifactLookup
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    API_BROWSER_SESSION_CREATED_BY,
    Extensions,
    PersistentBrowserSession,
    PersistentBrowserType,
    is_external_cdp_session,
    is_external_cdp_session_open,
    seconds_until_external_deadline,
)
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.services.request_reads import defer_file_link_issuance, note_returned_file_links
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsReceipt

LOG = structlog.get_logger()


async def _read_browser_session_artifacts(
    browser_session_ids: Collection[str], organization_id: str
) -> tuple[BrowserSessionArtifactLookup, bool]:
    """Read the downloads and recordings of all the sessions at once and answer each session's lookup from them.

    The second value is true if the read succeeded or reached its time limit.
    """
    by_session_and_type: dict[tuple[str, ArtifactType], list[Artifact]] = {}
    read_error: Exception | None = None
    try:
        async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT) as deadline:
            artifacts = await app.DATABASE.artifacts.list_artifacts_for_browser_sessions(
                browser_session_ids=browser_session_ids,
                organization_id=organization_id,
                artifact_types=(ArtifactType.DOWNLOAD, ArtifactType.RECORDING),
            )
    except Exception as exc:
        # A broken socket raises the same ``TimeoutError`` as our own limit.
        if deadline.expired():
            LOG.warning("Timeout getting browser session artifacts", browser_session_count=len(browser_session_ids))
        else:
            read_error = exc
    else:
        for artifact in artifacts:
            if artifact.browser_session_id is not None:
                key = (artifact.browser_session_id, artifact.artifact_type)
                by_session_and_type.setdefault(key, []).append(artifact)

    loaded_organization_id = organization_id

    async def lookup(*, browser_session_id: str, organization_id: str, artifact_type: ArtifactType) -> list[Artifact]:
        if read_error is not None:
            raise RuntimeError("Could not read browser session artifacts") from read_error
        if organization_id != loaded_organization_id:
            return []
        return by_session_and_type.get((browser_session_id, artifact_type), [])

    return lookup, read_error is None


class BrowserSessionResponse(BaseModel):
    """Response model for browser session information."""

    browser_session_id: str = Field(
        description="Unique identifier for the browser session. browser_session_id starts with `pbs_`.",
        examples=["pbs_123456"],
    )
    organization_id: str = Field(description="ID of the organization that owns this session")
    status: str | None = Field(
        None,
        description="Current status of the browser session",
        examples=["created", "running", "completed", "failed", "timeout"],
    )
    runnable_type: str | None = Field(
        None,
        description=(
            "Type of the current runnable associated with this session (workflow, task etc). "
            "`copilot_build_test_prestart` marks a browser Ember started before a test run."
        ),
        examples=["task", "workflow_run"],
    )
    runnable_id: str | None = Field(
        None, description="ID of the current runnable", examples=["tsk_123456", "wr_123456"]
    )
    timeout: int | None = Field(
        None,
        description="Timeout in minutes for the session. Timeout is applied after the session is started. Defaults to 60 minutes.",
        examples=[60, 120],
    )
    browser_address: str | None = Field(
        None,
        description="Url for connecting to the browser",
        examples=["http://localhost:9222", "wss://session-router.skyvern.com/pbs_123456"],
    )
    browser_address_redacted: bool = Field(
        False, description="Whether the browser address was withheld because this caller cannot connect"
    )
    app_url: str | None = Field(
        None,
        description="Url for the browser session page",
        examples=["https://app.skyvern.com/browser-session/pbs_123456"],
    )
    extensions: list[Extensions] | None = Field(
        None,
        description="A list of extensions installed in the browser session.",
    )
    browser_type: PersistentBrowserType | None = Field(
        default=None,
        description="The type of browser used for the session.",
    )
    browser_profile_id: str | None = Field(
        default=None,
        description="ID of the browser profile loaded into this session, if any. browser_profile_id starts with `bp_`.",
    )
    generate_browser_profile: bool = Field(
        default=False,
        description="Whether this session's browser profile will be saved when it ends so it can become a reusable browser profile.",
    )
    browser_settings: BrowserSettings | None = Field(
        default=None, description="Browser settings requested when the session was created."
    )
    browser_settings_receipt: BrowserSettingsReceipt | None = Field(
        default=None,
        description="What the browser reported after launch for the requested settings. Null until it is measured, "
        "and always null when no settings were requested.",
    )
    vnc_streaming_supported: bool = Field(
        False,
        description="Whether the browser session can serve a live view. Named before live view moved from VNC to "
        "CDP screencast; kept for compatibility.",
    )
    download_path: str | None = Field(None, description="The path where the browser session downloads files")
    downloaded_files: list[FileInfo] | None = Field(
        None, description="The list of files downloaded by the browser session"
    )
    recordings: list[FileInfo] | None = Field(None, description="The list of video recordings from the browser session")
    started_at: datetime | None = Field(None, description="Timestamp when the session was started")
    completed_at: datetime | None = Field(None, description="Timestamp when the session was completed")
    created_by: str | None = Field(
        None, description="ID of the user who created the session, or `copilot`. `copilot` means Ember."
    )
    created_at: datetime = Field(
        description="Timestamp when the session was created (the timestamp for the initial request)"
    )
    modified_at: datetime = Field(description="Timestamp when the session was last modified")
    deleted_at: datetime | None = Field(None, description="Timestamp when the session was deleted, if applicable")
    warning: str | None = Field(
        None,
        description="Advisory message about how the request was adjusted, if it was. Set when a requested timeout "
        "above the maximum was capped at creation, when an extension was granted less than it asked for, or when "
        "an extension was accepted but not yet confirmed; null otherwise.",
    )
    source: Literal["managed", "external"] = Field(
        "managed",
        description='"external" for a browser the caller registered and runs itself; "managed" for one Skyvern runs.',
    )
    remaining_lifetime_seconds: int | None = Field(
        None,
        description="Seconds left before a registered external browser's fixed deadline. Null for managed sessions "
        "and once the session has ended.",
    )

    @classmethod
    async def from_browser_session(
        cls,
        browser_session: PersistentBrowserSession,
        storage: BaseStorage | None = None,
        *,
        # False deliberately preserves the existing permissive timeout behavior for PATCH,
        # active-list, and history responses; the single-session GET opts into strict lookup.
        fail_download_lookup: bool = False,
        # When list routes query storage, they do so in parallel. Overlapping both listings would double concurrency.
        concurrent_listings: bool = False,
        # List routes supply these values to avoid per-session reads.
        live_view_supported: bool | None = None,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> BrowserSessionResponse:
        """
        Creates a BrowserSessionResponse from a PersistentBrowserSession object.

        Args:
            browser_session: The persistent browser session to convert
            fail_download_lookup: Raise a structured 503 when downloads cannot be listed.

        Returns:
            BrowserSessionResponse: The converted response object
        """
        app_url = (
            f"{settings.SKYVERN_APP_URL.rstrip('/')}/browser-session/{browser_session.persistent_browser_session_id}"
        )
        download_path = (
            f"/app/downloads/{browser_session.organization_id}/{browser_session.persistent_browser_session_id}"
        )
        artifacts_accessible = not storage or await app.AGENT_FUNCTION.can_access_browser_session_artifacts(
            get_request_principal(), browser_session.organization_id, browser_session.persistent_browser_session_id
        )
        downloaded_files: list[FileInfo] = []
        recordings: list[FileInfo] = []
        if storage and artifacts_accessible:

            async def list_downloads() -> list[FileInfo]:
                try:
                    async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                        with defer_file_link_issuance():
                            return await storage.get_shared_downloaded_files_in_browser_session(
                                organization_id=browser_session.organization_id,
                                browser_session_id=browser_session.persistent_browser_session_id,
                                artifact_lookup=artifact_lookup,
                            )
                except asyncio.TimeoutError:
                    LOG.warning(
                        "Timeout getting downloaded files",
                        browser_session_id=browser_session.persistent_browser_session_id,
                    )
                    if fail_download_lookup:
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={"code": "downloaded_files_unavailable", "retryable": True},
                        ) from None
                    return []

            async def list_recordings() -> list[FileInfo]:
                try:
                    async with asyncio.timeout(GET_DOWNLOADED_FILES_TIMEOUT):
                        with defer_file_link_issuance():
                            listed = await storage.get_shared_recordings_in_browser_session(
                                organization_id=browser_session.organization_id,
                                browser_session_id=browser_session.persistent_browser_session_id,
                                artifact_lookup=artifact_lookup,
                            )
                        if listed:
                            listed = await app.AGENT_FUNCTION.select_browser_session_recordings(
                                organization_id=browser_session.organization_id,
                                browser_session_id=browser_session.persistent_browser_session_id,
                                recordings=listed,
                                browser_vendor=browser_session.browser_vendor,
                            )
                        return listed
                except asyncio.TimeoutError:
                    LOG.warning(
                        "Timeout getting recordings", browser_session_id=browser_session.persistent_browser_session_id
                    )
                    return []

            if concurrent_listings:
                # Downloads is awaited first so its outcome still decides the response before recordings can.
                recordings_task = asyncio.create_task(list_recordings())
                try:
                    downloaded_files = await list_downloads()
                    recordings = await recordings_task
                finally:
                    # A downloads failure or a cancelled request must not leave the recordings listing running.
                    recordings_task.cancel()
                    await asyncio.gather(recordings_task, return_exceptions=True)
            else:
                downloaded_files = await list_downloads()
                recordings = await list_recordings()

            # Sort downloaded files by modified_at in descending order (newest first)
            # Treat None as "oldest".
            downloaded_files.sort(key=lambda f: (f.modified_at is not None, f.modified_at), reverse=True)
            # Sort recordings by modified_at in descending order (newest first)
            # Treat None as "oldest".
            recordings.sort(key=lambda f: (f.modified_at is not None, f.modified_at), reverse=True)
            note_returned_file_links(
                "browser_session",
                browser_session.persistent_browser_session_id,
                ArtifactType.RECORDING,
                ((file_info.url, file_info.artifact_id) for file_info in recordings),
            )
            note_returned_file_links(
                "browser_session",
                browser_session.persistent_browser_session_id,
                ArtifactType.DOWNLOAD,
                ((file_info.url, file_info.artifact_id) for file_info in downloaded_files),
            )

        browser_address = None
        if artifacts_accessible:
            browser_address = await app.AGENT_FUNCTION.resolve_browser_session_connect_url(
                organization_id=browser_session.organization_id,
                browser_session_id=browser_session.persistent_browser_session_id,
                browser_address=browser_session.browser_address,
                # A registered external browser is dialed only in-process, never minted a router URL.
                upstream_cdp_url=None if is_external_cdp_session(browser_session) else browser_session.upstream_cdp_url,
            )

        external = is_external_cdp_session(browser_session)
        remaining_lifetime_seconds = (
            max(0, int(seconds_until_external_deadline(browser_session)))
            if external and is_external_cdp_session_open(browser_session)
            else None
        )

        return cls(
            browser_session_id=browser_session.persistent_browser_session_id,
            organization_id=browser_session.organization_id,
            status=browser_session.status,
            runnable_type=browser_session.runnable_type,
            runnable_id=browser_session.runnable_id,
            timeout=browser_session.timeout_minutes,
            browser_address=browser_address,
            browser_address_redacted=not artifacts_accessible,
            vnc_streaming_supported=artifacts_accessible
            and bool(browser_session.ip_address or browser_session.browser_address)
            and (
                live_view_supported
                if live_view_supported is not None
                else await app.AGENT_FUNCTION.supports_live_view(
                    browser_session.persistent_browser_session_id,
                    ip_address=browser_session.ip_address,
                )
            ),
            app_url=app_url,
            started_at=browser_session.started_at,
            completed_at=browser_session.completed_at,
            created_at=browser_session.created_at,
            modified_at=browser_session.modified_at,
            deleted_at=browser_session.deleted_at,
            download_path=download_path,
            downloaded_files=downloaded_files if artifacts_accessible else None,
            recordings=recordings if artifacts_accessible else None,
            extensions=browser_session.extensions,
            browser_type=browser_session.browser_type,
            browser_profile_id=browser_session.browser_profile_id,
            generate_browser_profile=browser_session.generate_browser_profile,
            browser_settings=browser_session.browser_settings,
            browser_settings_receipt=browser_session.browser_settings_receipt,
            created_by=(
                None if browser_session.created_by == API_BROWSER_SESSION_CREATED_BY else browser_session.created_by
            ),
            source="external" if external else "managed",
            remaining_lifetime_seconds=remaining_lifetime_seconds,
        )

    @classmethod
    async def from_browser_sessions(
        cls, browser_sessions: Sequence[PersistentBrowserSession], storage: BaseStorage, *, organization_id: str
    ) -> list[BrowserSessionResponse]:
        """Convert one organization's sessions in a batch. Call inside ``Session.reading()`` to share the connection."""
        live_view_ids = await app.AGENT_FUNCTION.browser_session_ids_with_live_view(browser_sessions)
        artifact_lookup: BrowserSessionArtifactLookup | None = None
        rows_are_complete = False
        # Storage uses artifact rows only when the keyring is set. Each conversion checks access after this read, so the
        # rows exclude files added to a session after its check.
        if settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            artifact_lookup, rows_read = await _read_browser_session_artifacts(
                {browser_session.persistent_browser_session_id for browser_session in browser_sessions}, organization_id
            )
            rows_are_complete = rows_read and storage.artifact_rows_are_complete

        async def convert(browser_session: PersistentBrowserSession) -> BrowserSessionResponse:
            return await cls.from_browser_session(
                browser_session,
                storage,
                live_view_supported=browser_session.persistent_browser_session_id in live_view_ids,
                artifact_lookup=artifact_lookup,
            )

        if rows_are_complete:
            # No conversion waits for storage. Converting one at a time lets the access checks share the connection.
            responses = [await convert(browser_session) for browser_session in browser_sessions]
            # The checks cached their decisions in the caller's context. The caller's later checks must not reuse them.
            app.AGENT_FUNCTION.forget_authorization_decisions()
            return responses
        # Storage listings can take seconds, so return the connection to the pool and convert all sessions at once.
        # Each listing must directly follow its session's access check, so both stay in one task.
        async with app.DATABASE.Session.released():
            return await asyncio.gather(*[convert(browser_session) for browser_session in browser_sessions])
