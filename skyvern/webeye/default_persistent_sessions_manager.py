from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from http import HTTPStatus
from math import floor
from pathlib import Path
from typing import Any, cast

import structlog
from playwright._impl._errors import TargetClosedError

from skyvern.cli.core.ember_sessions import active_ember_session_ids
from skyvern.config import settings
from skyvern.exceptions import (
    BrowserSessionAlreadyEndedError,
    BrowserSessionAlreadyOccupiedError,
    BrowserSessionClosed,
    BrowserSessionNotExtendable,
    BrowserSessionNotFound,
    BrowserSessionNotRenewable,
    BrowserSessionOwnershipConflict,
    BrowserSettingsUnsupported,
    EgressRouteRefusal,
    EgressRouteUnavailable,
    MissingBrowserAddressError,
    SkyvernHTTPException,
)
from skyvern.forge import app
from skyvern.forge.sdk.api.files import resolve_run_download_id
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.aiohttp_helper import aiohttp_get_json
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.polls import wait_on_persistent_browser_address
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    EXTERNAL_CDP_BROWSER_VENDOR,
    BeforeSessionCommit,
    Extensions,
    FreshExitOutcome,
    FreshExitReceipt,
    NoAlternateReason,
    PersistentBrowserSession,
    PersistentBrowserSessionStatus,
    PersistentBrowserType,
    assert_runnable_owner,
    export_profile_storage_id,
    is_external_cdp_session,
    is_final_status,
    lost_external_browser_error,
    unusable_browser_session_error,
)
from skyvern.forge.sdk.streaming.registries import stream_tombstone_holds_session_lease
from skyvern.schemas.bot_protection import BotProtection
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_session_kind import BrowserSessionKind
from skyvern.schemas.browser_session_timeouts import (
    DEFAULT_TIMEOUT,
    EXTENSION_MIN_REMAINING_SECONDS,
    MAX_EXTENDED_TIMEOUT,
    MAX_LIFETIME_REACHED_MESSAGE,
    MAX_TIMEOUT,
    creation_timeout_minutes,
)
from skyvern.schemas.browser_settings import BrowserSettings, requested_timezone_id
from skyvern.schemas.run_enums import RunType
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput
from skyvern.webeye.browser_runtime_events import BrowserRuntimeLogContext
from skyvern.webeye.browser_settings_receipts import record_session_timezone_receipt
from skyvern.webeye.browser_state import BrowserState
from skyvern.webeye.cdp_ports import _allocate_cdp_port, _release_cdp_port
from skyvern.webeye.external_cdp_sessions import (
    arm_external_deadline,
    attach_registered_cdp_browser,
    disarm_external_deadline,
    disarm_released_deadline,
    is_external_cdp_session_expired,
    is_external_cdp_session_open,
    renew_external_cdp_session,
    seconds_until_external_deadline,
)
from skyvern.webeye.persistent_sessions_manager import (
    BROWSER_RETIREMENT_DENIED_NOTE,
    PBS_TASK_RUNNABLE_TYPE,
    BrowserOperation,
    BrowserOperationRejected,
    BrowserRetirement,
    BrowserRetirementReason,
    BrowserSessionExtension,
    PersistentSessionsManager,
)
from skyvern.webeye.real_browser_manager import RealBrowserManager
from skyvern.webeye.real_browser_state import is_external_browser_state
from skyvern.webeye.session_cookies import persist_session_cookies

LOG = structlog.get_logger()

# Grace margin past a session's timeout before reaping, so a reap can't race an in-flight renewal.
REAP_GRACE_SECONDS = 120


async def _probe_local_cdp_address(cdp_port: int) -> str | None:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", cdp_port), timeout=1)
        writer.close()
        await writer.wait_closed()
    except ConnectionRefusedError:
        LOG.info("Local browser did not open requested CDP port", cdp_port=cdp_port)
        return None
    except Exception:
        LOG.warning("Failed to connect to local browser CDP port", cdp_port=cdp_port, exc_info=True)
        return None

    try:
        # Chrome can take a beat to expose the debugging endpoint after the first page opens.
        version = await aiohttp_get_json(
            f"http://127.0.0.1:{cdp_port}/json/version",
            retry=2,
            retry_timeout=0.25,
            timeout=1,
        )
        browser_address = version.get("webSocketDebuggerUrl")
        if isinstance(browser_address, str) and browser_address:
            return browser_address
    except Exception:
        LOG.warning("Failed to probe local browser CDP address", cdp_port=cdp_port, exc_info=True)
        return None

    LOG.warning("Local browser CDP response did not include a websocket address", cdp_port=cdp_port)
    return None


async def _discard_browser_state(browser_state: BrowserState, cdp_port: int | None) -> None:
    if artifacts := browser_state.browser_artifacts:
        artifacts._local_profile_workflow_pending = False
    try:
        await browser_state.close(persist_session_state=False)
    finally:
        if cdp_port is not None:
            _release_cdp_port(cdp_port)


@dataclass
class BrowserSession:
    browser_state: BrowserState
    organization_id: str | None = None
    cdp_port: int | None = None
    retirement: BrowserRetirement = field(default_factory=BrowserRetirement)
    active_browser_operations: set[asyncio.Task[Any]] = field(default_factory=set)

    @property
    def retirement_started(self) -> asyncio.Event:
        return self.retirement.started


async def validate_session_for_renewal(
    database: AgentDB,
    session_id: str,
    organization_id: str,
) -> tuple[PersistentBrowserSession, datetime, int]:
    """
    Validate a specific browser session for renewal. Otherwise raise.
    """

    browser_session = await database.browser_sessions.get_persistent_browser_session(
        session_id=session_id,
        organization_id=organization_id,
    )

    if not browser_session:
        LOG.warning(
            "Attempted to renew non-existent browser session",
            browser_session_id=session_id,
            organization_id=organization_id,
        )
        raise BrowserSessionNotRenewable("Browser session does not exist", session_id)

    if browser_session.completed_at is not None:
        LOG.warning(
            "Attempted to renew completed browser session",
            browser_session_id=session_id,
            organization_id=organization_id,
        )
        raise BrowserSessionNotRenewable("Browser session has already completed", session_id)

    if browser_session.started_at is None or browser_session.timeout_minutes is None:
        LOG.warning(
            "Attempted to renew browser session that has not started yet",
            browser_session_id=session_id,
            organization_id=organization_id,
        )
        raise BrowserSessionNotRenewable("Browser session has not started yet", session_id)

    if browser_session.status not in [
        PersistentBrowserSessionStatus.created,
        PersistentBrowserSessionStatus.retry,
        PersistentBrowserSessionStatus.running,
    ]:
        LOG.warning(
            "Attempted to renew browser session that is not in the 'created', 'retry' or 'running' state",
            browser_session_id=session_id,
            organization_id=organization_id,
        )
        raise BrowserSessionNotRenewable(
            "Browser session is not in the 'created', 'retry' or 'running' state", session_id
        )

    started_at_utc = (
        browser_session.started_at.replace(tzinfo=timezone.utc)
        if browser_session.started_at.tzinfo is None
        else browser_session.started_at
    )

    return browser_session, started_at_utc, browser_session.timeout_minutes


def _renewal_extension_minutes(new_timeout_datetime: datetime, current_timeout_datetime: datetime) -> int:
    """Minutes to extend a session by so its expiry never moves earlier than it already is.

    A fresh DEBUG_SESSION_TIMEOUT_MINUTES window from now can land before the session's existing
    expiry (any session created with a longer budget), which would otherwise shorten it.
    """
    return max(0, floor((new_timeout_datetime - current_timeout_datetime).total_seconds() / 60))


async def extend_session(
    database: AgentDB, session_id: str, organization_id: str, additional_minutes: int
) -> BrowserSessionExtension:
    """Grant a live session more lifetime by moving its timeout, clamped to the maximum extended lifetime."""
    browser_session = await database.browser_sessions.get_persistent_browser_session(
        session_id=session_id,
        organization_id=organization_id,
    )
    if browser_session is None:
        raise BrowserSessionNotFound(session_id)
    if browser_session.completed_at is not None or is_final_status(browser_session.status):
        raise BrowserSessionNotExtendable("browser session has already ended", session_id)

    current_timeout_minutes = browser_session.timeout_minutes or DEFAULT_TIMEOUT
    headroom_minutes = MAX_EXTENDED_TIMEOUT - current_timeout_minutes
    if headroom_minutes <= 0:
        raise BrowserSessionNotExtendable(MAX_LIFETIME_REACHED_MESSAGE, session_id)
    if browser_session.started_at is not None:
        started_at_utc = (
            browser_session.started_at.replace(tzinfo=timezone.utc)
            if browser_session.started_at.tzinfo is None
            else browser_session.started_at
        )
        remaining_seconds = current_timeout_minutes * 60 - (datetime.now(timezone.utc) - started_at_utc).total_seconds()
        if remaining_seconds < EXTENSION_MIN_REMAINING_SECONDS:
            raise BrowserSessionNotExtendable("browser session has expired", session_id)

    granted_minutes = min(additional_minutes, headroom_minutes)
    updated = await database.browser_sessions.update_persistent_browser_session(
        session_id,
        organization_id=organization_id,
        timeout_minutes=current_timeout_minutes + granted_minutes,
    )
    LOG.info(
        "Extended browser session",
        requested_minutes=additional_minutes,
        granted_minutes=granted_minutes,
        timeout_minutes=current_timeout_minutes + granted_minutes,
        session_id=session_id,
        organization_id=organization_id,
        lifecycle_event="browser_session_timeout_extended",
        browser_session_id=session_id,
    )
    return BrowserSessionExtension(session=updated, granted_minutes=granted_minutes)


async def renew_session(
    database: AgentDB, session_id: str, organization_id: str, *, workflow_run_id: str | None = None
) -> PersistentBrowserSession:
    """
    Renew a specific browser session, if it is deemed renewable.
    """

    browser_session, started_at_utc, current_timeout_minutes = await validate_session_for_renewal(
        database,
        organization_id=organization_id,
        session_id=session_id,
    )

    right_now = datetime.now(timezone.utc)
    current_timeout_datetime = started_at_utc + timedelta(minutes=float(current_timeout_minutes))
    minutes_left = (current_timeout_datetime - right_now).total_seconds() / 60

    if minutes_left >= settings.DEBUG_SESSION_TIMEOUT_THRESHOLD_MINUTES:
        new_timeout_datetime = right_now + timedelta(minutes=settings.DEBUG_SESSION_TIMEOUT_MINUTES)
        minutes_diff = _renewal_extension_minutes(new_timeout_datetime, current_timeout_datetime)
        # Automatic renewal stays within the creation cap; only the extend endpoint goes past it.
        new_timeout_minutes = min(current_timeout_minutes + minutes_diff, max(MAX_TIMEOUT, current_timeout_minutes))
        minutes_diff = new_timeout_minutes - current_timeout_minutes
        if minutes_diff == 0:
            return browser_session

        browser_session = await database.browser_sessions.update_persistent_browser_session(
            session_id,
            organization_id=organization_id,
            timeout_minutes=new_timeout_minutes,
        )

        LOG.info(
            f"Extended browser session by {minutes_diff} minute(s)",
            minutes_diff=minutes_diff,
            session_id=session_id,
            organization_id=organization_id,
            lifecycle_event="browser_session_timeout_extended",
            browser_session_id=session_id,
            workflow_run_id=workflow_run_id,
        )

        return browser_session

    raise BrowserSessionNotRenewable("Session has expired", session_id)


async def update_status(
    db: AgentDB,
    session_id: str,
    organization_id: str,
    status: str,
    *,
    started_at: datetime | None = None,
    browser_address: str | None = None,
    upstream_cdp_url: str | None = None,
) -> PersistentBrowserSession | None:
    persistent_browser_session = await db.browser_sessions.get_persistent_browser_session(session_id, organization_id)

    if not persistent_browser_session:
        LOG.warning(
            "Cannot update browser session status, browser session not found in database",
            organization_id=organization_id,
            session_id=session_id,
            desired_status=status,
        )
        return None

    if is_final_status(persistent_browser_session.status):
        LOG.warning(
            "Attempted to update browser session status when it is already final",
            browser_session_id=session_id,
            organization_id=organization_id,
            desired_status=status,
            current_status=persistent_browser_session.status,
        )
        return None

    LOG.info(
        "Updating browser session status",
        browser_session_id=session_id,
        organization_id=organization_id,
        browser_status=status,
    )

    completed_at = datetime.now(timezone.utc) if is_final_status(status) else None
    try:
        persistent_browser_session = await db.browser_sessions.update_persistent_browser_session(
            session_id,
            status=status,
            organization_id=organization_id,
            completed_at=completed_at,
            started_at=started_at,
            browser_address=browser_address,
            upstream_cdp_url=upstream_cdp_url,
        )
    except BrowserSessionAlreadyEndedError:
        # The row went terminal between the pre-read above and this write; the contract is
        # "None when final", so honor it rather than resurrect the ended session.
        LOG.warning(
            "Browser session ended before its status update landed",
            browser_session_id=session_id,
            organization_id=organization_id,
            desired_status=status,
        )
        return None

    return persistent_browser_session


class DefaultPersistentSessionsManager(PersistentSessionsManager):
    """Default (OSS) implementation of PersistentSessionsManager protocol."""

    @asynccontextmanager
    async def browser_operation(
        self,
        session_id: str,
        browser_state: BrowserState,
    ) -> AsyncIterator[BrowserOperation | BrowserOperationRejected]:
        operation_task = asyncio.current_task()
        if operation_task is None:
            raise RuntimeError("A browser operation requires an asyncio task")
        current = self._browser_sessions.get(session_id)
        if current is None:
            yield BrowserOperationRejected(BrowserRetirementReason.session_ending)
            return
        if current.browser_state is not browser_state:
            yield BrowserOperationRejected(BrowserRetirementReason.replacement)
            return
        if current.retirement.started.is_set():
            yield BrowserOperationRejected(current.retirement.reason or BrowserRetirementReason.session_ending)
            return
        current.active_browser_operations.add(operation_task)
        try:
            yield BrowserOperation(current.browser_state, current.retirement)
        finally:
            current.active_browser_operations.discard(operation_task)

    def _retire_browser_session(
        self,
        session_id: str,
        *,
        expected: BrowserSession | None = None,
        reason: BrowserRetirementReason = BrowserRetirementReason.replacement,
    ) -> BrowserSession | None:
        current = self._browser_sessions.get(session_id)
        if current is None or (expected is not None and current is not expected):
            return None
        current.retirement.begin(reason)
        self._browser_sessions.pop(session_id, None)
        for operation_task in tuple(current.active_browser_operations):
            current.retirement.cancel(operation_task)
        return current

    instance: DefaultPersistentSessionsManager | None = None
    _browser_sessions: dict[str, BrowserSession] = dict()
    _background_tasks: set[asyncio.Task[None]] = set()
    _launch_tasks: dict[str, asyncio.Task[None]] = {}
    _close_cleanup_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
    _external_connect_locks: dict[str, asyncio.Lock] = {}
    _external_deadlines: dict[str, asyncio.Task[None]] = {}
    _reaper_task: asyncio.Task[None] | None = None
    database: AgentDB

    @classmethod
    def _retain_background_task(cls, task: asyncio.Task[None]) -> None:
        cls._background_tasks.add(task)

        def _finish(finished: asyncio.Task[None]) -> None:
            cls._background_tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_finish)

    def __new__(cls, database: AgentDB) -> DefaultPersistentSessionsManager:
        if cls.instance is None:
            new_instance = super().__new__(cls)
            cls.instance = new_instance
            cls.instance.database = database
            return new_instance

        cls.instance.database = database
        return cls.instance

    def watch_session_pool(self) -> None:
        """No-op in OSS: browsers run in-process, no external pool to monitor."""

    def get_browser_session_startup_timeout_seconds(self) -> float:
        return settings.BROWSER_SESSION_STARTUP_TIMEOUT_SECONDS

    def can_probe_registered_browser_state(self) -> bool:
        return True

    def launches_browser_on_create(self) -> bool:
        return settings.BROWSER_STREAMING_MODE == "cdp" or settings.BROWSER_TYPE == "cdp-connect"

    def supports_evict_and_reconnect(self) -> bool:
        # ``get_browser_state`` is a pure dict lookup against ``_browser_sessions``; it
        # does not reconnect after eviction. Callers must not run the evict-and-reconnect
        # recovery against this manager — the evict closes the only cached BrowserState
        # and leaves the session uncacheable for the rest of its lifetime, which also
        # breaks profile/video cleanup at ``close_session``.
        return False

    async def begin_session(
        self,
        *,
        browser_session_id: str,
        runnable_type: str,
        runnable_id: str,
        organization_id: str,
        attempt_number: int | None = None,
        dispatch_claim_started_at: datetime | None = None,
        expected_browser_session_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
    ) -> str:
        """
        Attempt to begin a session.

        TODO: cloud-side, temporal and ECS fargate are used to effect the session. These tools are not presently
        available OSS-side.
        """

        LOG.info("Begin browser session", browser_session_id=browser_session_id)

        try:
            persistent_browser_session = await self.database.browser_sessions.get_persistent_browser_session(
                browser_session_id, organization_id
            )

            if persistent_browser_session is None:
                raise Exception(f"Persistent browser session not found for {browser_session_id}")

            unusable = unusable_browser_session_error(persistent_browser_session)
            if unusable is not None:
                raise unusable

            runnable_generation_id = expected_runnable_generation_id or uuid.uuid4().hex
            await self.occupy_browser_session(
                session_id=browser_session_id,
                runnable_type=runnable_type,
                runnable_id=runnable_id,
                organization_id=organization_id,
                runnable_generation_id=runnable_generation_id,
                expected_runnable_generation_id=expected_runnable_generation_id,
                attempt_number=attempt_number,
                dispatch_claim_started_at=dispatch_claim_started_at,
                expected_browser_session_id=expected_browser_session_id,
                download_run_id=resolve_run_download_id(skyvern_context.current(), fallback_run_id=runnable_id),
            )
        except BaseException as error:
            if attempt_number is not None:
                error.add_note(BROWSER_RETIREMENT_DENIED_NOTE)
            raise

        if is_external_cdp_session(persistent_browser_session):
            arm_external_deadline(
                self,
                self.database.browser_sessions,
                persistent_browser_session,
                self._external_deadlines,
                runnable_id=runnable_id,
                runnable_generation_id=runnable_generation_id,
            )
        LOG.info("Browser session begin", browser_session_id=browser_session_id)
        return runnable_generation_id

    async def get_browser_address(self, session_id: str, organization_id: str) -> str:
        address = await wait_on_persistent_browser_address(self.database, session_id, organization_id)

        if address is None:
            raise MissingBrowserAddressError(session_id)

        return address

    async def get_browser_address_if_ready(
        self,
        session_id: str,
        organization_id: str,
        *,
        timeout: float = 0.0,
        poll_interval: float = 0.25,
    ) -> str | None:
        browser_session = await self.database.browser_sessions.get_persistent_browser_session(
            session_id, organization_id
        )
        if browser_session is None or is_final_status(browser_session.status):
            return None
        if browser_session.is_browser_ready and browser_session.browser_address:
            return browser_session.browser_address
        if timeout <= 0:
            return None
        return await wait_on_persistent_browser_address(
            self.database,
            session_id,
            organization_id,
            timeout=max(1, int(timeout)),
            poll_interval=poll_interval,
        )

    async def get_session_by_runnable_id(
        self, runnable_id: str, organization_id: str
    ) -> PersistentBrowserSession | None:
        """Get a specific browser session by runnable ID."""
        return await self.database.browser_sessions.get_persistent_browser_session_by_runnable_id(
            runnable_id, organization_id
        )

    async def get_active_sessions(self, organization_id: str) -> list[PersistentBrowserSession]:
        """Get all active sessions for an organization."""
        return await self.database.browser_sessions.get_active_persistent_browser_sessions(
            organization_id, include_external_cdp=True
        )

    async def get_browser_state(
        self,
        session_id: str,
        organization_id: str | None = None,
        *,
        acquire: bool = False,
        expected_runnable_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        download_run_id: str | None = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        url: str | None = None,
        workflow_permanent_id: str | None = None,
    ) -> BrowserState | None:
        """Get a specific browser session's state by session ID."""
        browser_session = self._browser_sessions.get(session_id)
        if (
            browser_session is not None
            and browser_session.organization_id is not None
            and organization_id is not None
            and browser_session.organization_id != organization_id
        ):
            return None
        if browser_session is None or is_external_browser_state(browser_session.browser_state):
            browser_state = await self._get_external_browser_state(
                session_id,
                organization_id,
                browser_session,
                expected_runnable_id=expected_runnable_id,
                expected_runnable_generation_id=expected_runnable_generation_id,
            )
        else:
            browser_state = browser_session.browser_state
        if browser_state is not None and acquire:
            browser_state.bind_runtime_event_context(
                BrowserRuntimeLogContext.for_run(
                    workflow_run_id=workflow_run_id,
                    task_id=task_id,
                    browser_session_id=session_id,
                    organization_id=organization_id,
                )
            )
            browser_state.record_browser_acquisition(
                "reuse" if browser_session is not None and browser_state is browser_session.browser_state else "attach"
            )
        return browser_state

    async def _get_external_browser_state(
        self,
        session_id: str,
        organization_id: str | None,
        cached: BrowserSession | None,
        *,
        expected_runnable_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
    ) -> BrowserState | None:
        """Every attach re-reads the org-scoped row, so ownership and expiry hold on a warm cache too."""
        if organization_id is None:
            return None
        try:
            row = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
        except Exception:
            if cached is not None:
                raise
            LOG.warning("Could not read the session row on a cache miss", session_id=session_id, exc_info=True)
            return None
        if row is None or not is_external_cdp_session(row):
            return None
        if not is_external_cdp_session_open(row):
            if cached is not None:
                await self.evict_cached_browser_state(
                    session_id, organization_id, expected=cached.browser_state, detach_remote_driver=True
                )
            self._external_connect_locks.pop(session_id, None)
            return None
        if is_external_cdp_session_expired(row):
            await self.close_session(organization_id, session_id, reason=BrowserSessionCloseReason.expired)
            raise lost_external_browser_error(row)
        assert_runnable_owner(row, expected_runnable_id, expected_runnable_generation_id)
        if cached is not None:
            if cached.browser_state.is_connected():
                return cached.browser_state
            await self.evict_cached_browser_state(
                session_id, organization_id, expected=cached.browser_state, detach_remote_driver=True
            )
        async with self._external_connect_locks.setdefault(session_id, asyncio.Lock()):
            current = self._browser_sessions.get(session_id)
            if current is not None:
                if expected_runnable_id is not None:
                    # The lease can change hands while this caller waited behind another attach.
                    latest = await self.database.browser_sessions.get_persistent_browser_session(
                        session_id, organization_id
                    )
                    if latest is None:
                        return None
                    assert_runnable_owner(latest, expected_runnable_id, expected_runnable_generation_id)
                return current.browser_state
            assert row.upstream_cdp_url is not None
            browser_state = await attach_registered_cdp_browser(row.upstream_cdp_url)
            # A close that landed or started while the connect was in flight must win over publishing it: an
            # in-flight close has already released the cache but not yet closed the row.
            try:
                row = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
            except BaseException:
                # Until it is published nothing else owns the new driver, so a cancelled read must release it.
                await browser_state.close()
                raise
            if (
                row is None
                or (organization_id, session_id) in self._close_cleanup_tasks
                or not is_external_cdp_session_open(row)
                or is_external_cdp_session_expired(row)
            ):
                await browser_state.close()
                return None
            try:
                assert_runnable_owner(row, expected_runnable_id, expected_runnable_generation_id)
            except BrowserSessionOwnershipConflict:
                await browser_state.close()
                raise
            await self.set_browser_state(session_id, browser_state, organization_id)
        return browser_state

    def get_cached_browser_state_for_release(
        self,
        session_id: str,
        *,
        expected_runnable_id: str,
        expected_runnable_generation_id: str,
    ) -> BrowserState | None:
        cached = self._browser_sessions.get(session_id)
        return cached.browser_state if cached is not None else None

    async def get_observer_browser_state(
        self, session_id: str, organization_id: str | None = None, *, for_profile_capture: bool = False
    ) -> BrowserState | None:
        """The state this process already drives, so watching it adopts nothing."""
        return await self.get_browser_state(session_id, organization_id)

    async def release_observer_browser_state(self, session_id: str, browser_state: BrowserState) -> None:
        """Nothing was adopted: this process drives the browser, and the run still needs it."""
        return None

    async def set_browser_state(
        self,
        session_id: str,
        browser_state: BrowserState,
        organization_id: str | None = None,
        *,
        may_publish: Callable[[], bool] | None = None,
    ) -> bool:
        current = self._browser_sessions.get(session_id)
        if current is not None and current.browser_state is browser_state:
            current.organization_id = organization_id
            return True
        if may_publish is not None and not may_publish():
            return False
        if current is not None:
            self._retire_browser_session(session_id, expected=current)
        browser_session = BrowserSession(browser_state=browser_state, organization_id=organization_id)
        self._browser_sessions[session_id] = browser_session
        return True

    async def evict_cached_browser_state(
        self,
        session_id: str,
        organization_id: str | None = None,
        expected: BrowserState | None = None,
        *,
        detach_remote_driver: bool = False,
        only_if_unleased: bool = False,
    ) -> bool:
        cached = self._browser_sessions.get(session_id)
        if cached is None:
            return False
        if expected is not None and cached.browser_state is not expected:
            return False
        if only_if_unleased and cached.active_browser_operations:
            return False
        cached = self._retire_browser_session(
            session_id,
            expected=cached,
            reason=BrowserRetirementReason.session_ending,
        )
        if cached is None:
            return False
        try:
            if detach_remote_driver:
                await cached.browser_state.detach_remote_driver()
            else:
                await cached.browser_state.close()
        except TargetClosedError:
            LOG.info(
                "Browser context already closed during evict",
                session_id=session_id,
            )
        except Exception:
            LOG.warning(
                "Error while closing evicted browser session",
                session_id=session_id,
                exc_info=True,
            )
        return True

    async def get_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        reconcile_in_background: bool = False,
    ) -> PersistentBrowserSession | None:
        """Get a specific browser session by session ID."""
        return await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)

    async def create_session(
        self,
        organization_id: str,
        proxy_location: ProxyLocationInput | None = ProxyLocation.RESIDENTIAL,
        url: str | None = None,
        runnable_id: str | None = None,
        runnable_type: str | None = None,
        timeout_minutes: int | None = None,
        extensions: list[Extensions] | None = None,
        browser_type: PersistentBrowserType | None = None,
        proxy_session_id: str | None = None,
        is_high_priority: bool = False,
        browser_profile_id: str | None = None,
        generate_browser_profile: bool = False,
        inherit_profile_proxy: bool = False,
        bound_workflow_permanent_id: str | None = None,
        bound_key: str | None = None,
        wait_for_startup: bool = True,
        needs_live_view: bool = False,
        request_deadline_epoch_ms: int | None = None,
        queue_deadline_epoch_ms: int | None = None,
        workflow_run_id: str | None = None,
        *,
        session_kind: BrowserSessionKind,
        profile_read_only: bool = False,
        created_by: str | None = None,
        attempt_number: int | None = None,
        dispatch_claim_started_at: datetime | None = None,
        expected_browser_session_id: str | None = None,
        browser_settings: BrowserSettings | None = None,
        created_for_workflow_run_id: str | None = None,
        created_for_workflow_permanent_id: str | None = None,
        bot_protection: BotProtection | None = None,
        before_commit: BeforeSessionCommit | None = None,
        workflow_permanent_id: str | None = None,
        routing_task_url: str | None = None,
        enable_external_downloads: bool = False,
        egress_route_id: str | None = None,
    ) -> PersistentBrowserSession:
        """Create a new browser session for an organization and return its ID with the browser state."""
        if egress_route_id is not None:
            raise EgressRouteUnavailable(EgressRouteRefusal.not_found)
        if enable_external_downloads:
            raise SkyvernHTTPException(
                "External downloads require Anchor infrastructure.", status_code=HTTPStatus.BAD_REQUEST
            )
        # The browser launches after this returns, so a dialed CDP browser that cannot take a timezone is refused now.
        if settings.BROWSER_TYPE == "cdp-connect" and requested_timezone_id(browser_settings) is not None:
            raise BrowserSettingsUnsupported()
        LOG.info(
            "Creating new browser session",
            organization_id=organization_id,
            session_kind=session_kind,
        )
        try:
            session = await self.database.browser_sessions.create_persistent_browser_session(
                organization_id=organization_id,
                workflow_run_id=workflow_run_id,
                attempt_number=attempt_number,
                dispatch_claim_started_at=dispatch_claim_started_at,
                expected_browser_session_id=expected_browser_session_id,
                runnable_type=runnable_type,
                runnable_id=runnable_id,
                timeout_minutes=creation_timeout_minutes(timeout_minutes),
                proxy_location=proxy_location,
                proxy_session_id=proxy_session_id,
                extensions=extensions,
                browser_type=browser_type,
                browser_profile_id=browser_profile_id,
                generate_browser_profile=generate_browser_profile,
                inherit_profile_proxy=inherit_profile_proxy,
                bound_workflow_permanent_id=bound_workflow_permanent_id,
                bound_key=bound_key,
                download_run_id=resolve_run_download_id(skyvern_context.current(), fallback_run_id=runnable_id),
                profile_read_only=profile_read_only,
                created_by=created_by,
                browser_settings=browser_settings,
                created_for_workflow_run_id=created_for_workflow_run_id,
                created_for_workflow_permanent_id=created_for_workflow_permanent_id,
                before_commit=before_commit,
            )
        except BaseException as error:
            # A failed acknowledgement does not prove the committed session is an orphan.
            if attempt_number is not None:
                error.add_note(BROWSER_RETIREMENT_DENIED_NOTE)
            raise

        # Launch the browser immediately for standalone sessions so the
        # screencast/CDP input endpoints can connect. Triggered both by the
        # in-process CDP streaming mode and by cdp-connect, which forwards to a
        # remote browser and still needs a registered BrowserState locally.
        if self.launches_browser_on_create() and runnable_id is None:
            session_id = session.persistent_browser_session_id
            task = asyncio.create_task(
                self._launch_browser_for_session(session_id, organization_id, proxy_location, url)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            self._launch_tasks[session_id] = task
            task.add_done_callback(lambda _: self._launch_tasks.pop(session_id, None))

        return session

    async def wait_for_browser_launch(self, session_id: str, organization_id: str) -> bool:
        launch = self._launch_tasks.get(session_id)
        if launch is not None:
            # asyncio.wait never cancels the launch, so a caller that stops waiting leaves it running.
            await asyncio.wait({launch})
        # A launch can finish while the caller's own lookup is still awaiting the database.
        return launch is not None or session_id in self._browser_sessions

    async def _launch_browser_for_session(
        self,
        session_id: str,
        organization_id: str,
        proxy_location: ProxyLocationInput | None = None,
        url: str | None = None,
    ) -> None:
        cdp_port: int | None = None
        browser_state: BrowserState | None = None
        try:
            session = await self.get_session(session_id, organization_id)
            if session is None or is_final_status(session.status) or session.completed_at is not None:
                LOG.info(
                    "Session closed before browser launch, skipping browser launch",
                    browser_session_id=session_id,
                )
                return

            launch_proxy_location = session.proxy_location if session.proxy_location is not None else proxy_location
            extra_http_headers = app.AGENT_FUNCTION.build_proxy_session_extra_http_headers(session.proxy_session_id)
            if settings.BROWSER_TYPE != "cdp-connect":
                cdp_port = _allocate_cdp_port()

            browser_state = await cast(RealBrowserManager, app.BROWSER_MANAGER)._create_browser_state(
                proxy_location=launch_proxy_location,
                url=url,
                organization_id=organization_id,
                extra_http_headers=extra_http_headers,
                browser_profile_id=session.browser_profile_id,
                browser_session_id=session_id,
                profile_read_only=session.profile_read_only,
                cdp_port=cdp_port,
                profile_export_fork=bool(session.browser_profile_id and session.generate_browser_profile),
                timezone_id=requested_timezone_id(session.browser_settings),
                runtime_event_context=BrowserRuntimeLogContext(
                    browser_session_id=session_id,
                    organization_id=organization_id,
                    org_age=BrowserRuntimeLogContext.for_run(organization_id=organization_id).org_age,
                ),
            )
            await browser_state.get_or_create_page(
                url=url or "about:blank",
                proxy_location=launch_proxy_location,
                organization_id=organization_id,
                extra_http_headers=extra_http_headers,
            )
            if requested_timezone_id(session.browser_settings) is not None:
                await record_session_timezone_receipt(session, await browser_state.get_working_page())
            browser_address = await _probe_local_cdp_address(cdp_port) if cdp_port is not None else None

            session = await self.get_session(session_id, organization_id)
            if session is None or is_final_status(session.status) or session.completed_at is not None:
                LOG.info(
                    "Session closed during browser launch, discarding browser",
                    browser_session_id=session_id,
                )
                discarded_cdp_port = cdp_port
                cdp_port = None
                await _discard_browser_state(browser_state, discarded_cdp_port)
                return

            if session_id in self._browser_sessions:
                LOG.info(
                    "Session already has browser state, discarding duplicate",
                    browser_session_id=session_id,
                )
                discarded_cdp_port = cdp_port
                cdp_port = None
                await _discard_browser_state(browser_state, discarded_cdp_port)
                return

            if session.browser_profile_id is not None:
                # Written before the session is registered, so a caller that waits for the browser state
                # reads the load outcome and never the column's default of True.
                await self.database.browser_sessions.update_persistent_browser_session(
                    session_id,
                    organization_id=organization_id,
                    browser_profile_loaded=(
                        browser_state.browser_artifacts.applied_browser_profile_id == session.browser_profile_id
                    ),
                )

            launched_session = BrowserSession(
                browser_state=browser_state,
                organization_id=organization_id,
                cdp_port=cdp_port,
            )
            self._browser_sessions[session_id] = launched_session
            cdp_port = None

            result = await self.update_status(
                session_id,
                organization_id,
                PersistentBrowserSessionStatus.running,
                started_at=datetime.now(timezone.utc),
                browser_address=browser_address,
                upstream_cdp_url=browser_address,
            )
            if result is None:
                discarded_session = self._retire_browser_session(
                    session_id,
                    expected=launched_session,
                    reason=BrowserRetirementReason.session_ending,
                )
                await _discard_browser_state(
                    browser_state,
                    discarded_session.cdp_port if discarded_session is not None else None,
                )
                return
            LOG.info(
                "Browser launched for standalone session",
                browser_session_id=session_id,
                organization_id=organization_id,
            )
        except Exception:
            if cdp_port is not None:
                if browser_state is not None:
                    try:
                        await browser_state.close()
                    except Exception:
                        LOG.warning(
                            "Failed to close browser after standalone launch failure",
                            browser_session_id=session_id,
                            organization_id=organization_id,
                            exc_info=True,
                        )
                _release_cdp_port(cdp_port)
            LOG.exception(
                "Failed to launch browser for standalone session",
                browser_session_id=session_id,
                organization_id=organization_id,
            )

    async def resolve_session_proxy_location(
        self,
        browser_session: PersistentBrowserSession,
        proxy_location: ProxyLocationInput,
        *,
        workflow_permanent_id: str | None = None,
    ) -> ProxyLocationInput:
        return proxy_location

    async def session_records_managed_egress(self, browser_session: PersistentBrowserSession) -> bool:
        return True

    async def create_fresh_exit_session(
        self,
        *,
        organization_id: str,
        prior_browser_session_id: str,
        proxy_location: ProxyLocationInput,
        browser_profile_id: str | None,
        session_kind: BrowserSessionKind,
        created_for_workflow_permanent_id: str | None = None,
    ) -> FreshExitReceipt:
        return FreshExitReceipt(
            outcome=FreshExitOutcome.no_alternate,
            reason=NoAlternateReason.unsupported,
            prior_browser_session_id=prior_browser_session_id,
        )

    async def occupy_browser_session(
        self,
        session_id: str,
        runnable_type: str,
        runnable_id: str,
        organization_id: str,
        *,
        runnable_generation_id: str | None = None,
        download_run_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        attempt_number: int | None = None,
        dispatch_claim_started_at: datetime | None = None,
        expected_browser_session_id: str | None = None,
    ) -> None:
        """Occupy a specific browser session."""
        try:
            await self.database.browser_sessions.occupy_persistent_browser_session(
                session_id=session_id,
                runnable_type=runnable_type,
                runnable_id=runnable_id,
                organization_id=organization_id,
                runnable_generation_id=runnable_generation_id,
                expected_runnable_generation_id=expected_runnable_generation_id,
                attempt_number=attempt_number,
                dispatch_claim_started_at=dispatch_claim_started_at,
                expected_browser_session_id=expected_browser_session_id,
                download_run_id=download_run_id,
            )
        except BrowserSessionAlreadyOccupiedError as error:
            if attempt_number is not None or expected_runnable_generation_id is not None:
                error.add_note(BROWSER_RETIREMENT_DENIED_NOTE)
            try:
                current = await self.database.browser_sessions.get_persistent_browser_session(
                    session_id, organization_id
                )
                unusable = unusable_browser_session_error(current) if current is not None else None
                if unusable is not None:
                    # A startup timeout stays a BrowserSessionClosed here: the reuse path catches only that type.
                    raise (
                        unusable if isinstance(unusable, BrowserSessionClosed) else BrowserSessionClosed(session_id)
                    ) from None
            except BaseException as classification_error:
                if BROWSER_RETIREMENT_DENIED_NOTE in getattr(error, "__notes__", ()):
                    classification_error.add_note(BROWSER_RETIREMENT_DENIED_NOTE)
                raise
            raise

    async def renew_or_close_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        workflow_run_id: str | None = None,
        close_on_failure: bool = True,
    ) -> PersistentBrowserSession:
        session = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
        if is_external_cdp_session(session):
            return await renew_external_cdp_session(self, session, close_on_failure=close_on_failure)
        try:
            return await renew_session(self.database, session_id, organization_id, workflow_run_id=workflow_run_id)
        except BrowserSessionNotRenewable:
            if not close_on_failure:
                raise
            session = await self.get_session(session_id, organization_id)
            # Don't close sessions that haven't started yet (browser still launching)
            # unless they're stuck (older than 120s)
            if session is not None and session.started_at is None and session.completed_at is None:
                created_at_utc = (
                    session.created_at.replace(tzinfo=timezone.utc)
                    if session.created_at.tzinfo is None
                    else session.created_at
                )
                age_seconds = (datetime.now(timezone.utc) - created_at_utc).total_seconds()
                if age_seconds < 120:
                    raise
            # Session doesn't exist, has started, is completed, or is stuck — close it
            if session is None or session.completed_at is None:
                await self.close_session(organization_id, session_id, reason=BrowserSessionCloseReason.expired)
            raise

    async def extend_session(
        self, session_id: str, organization_id: str, additional_minutes: int
    ) -> BrowserSessionExtension:
        return await extend_session(self.database, session_id, organization_id, additional_minutes)

    async def seconds_until_fixed_deadline(self, session_id: str, organization_id: str) -> float | None:
        """Only a registered external browser has one; browsers this process owns can always be given longer."""
        session = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
        if is_external_cdp_session(session):
            return seconds_until_external_deadline(session)
        return None

    async def remaining_lifetime_seconds(self, session_id: str, organization_id: str) -> float | None:
        """Only a registered external browser has a cap here: its fixed registration deadline."""
        session = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
        if is_external_cdp_session(session):
            return seconds_until_external_deadline(session)
        return None

    async def update_status(
        self,
        session_id: str,
        organization_id: str,
        status: str,
        *,
        started_at: datetime | None = None,
        browser_address: str | None = None,
        upstream_cdp_url: str | None = None,
    ) -> PersistentBrowserSession | None:
        return await update_status(
            self.database,
            session_id,
            organization_id,
            status,
            started_at=started_at,
            browser_address=browser_address,
            upstream_cdp_url=upstream_cdp_url,
        )

    async def release_browser_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        expected_runnable_id: str | None = None,
        expected_runnable_generation_id: str | None = None,
        allow_retirement_release: bool = False,
        expected_browser_state: BrowserState | None = None,
    ) -> bool:
        """Release a specific browser session."""
        if not await self._detach_external_driver_of_owner(
            session_id, organization_id, expected_runnable_id, expected_runnable_generation_id
        ):
            return False
        armed_deadline = self._external_deadlines.get(session_id)
        if allow_retirement_release:
            released = await self.database.browser_sessions.release_persistent_browser_session(
                session_id,
                organization_id,
                expected_runnable_id=expected_runnable_id,
                expected_runnable_generation_id=expected_runnable_generation_id,
                allow_retirement_release=True,
            )
        else:
            released = await self.database.browser_sessions.release_persistent_browser_session(
                session_id,
                organization_id,
                expected_runnable_id=expected_runnable_id,
                expected_runnable_generation_id=expected_runnable_generation_id,
            )
        if released is None:
            return False
        disarm_released_deadline(self._external_deadlines, session_id, armed_deadline)
        return True

    async def release_stale_browser_session(
        self,
        session_id: str,
        organization_id: str,
        *,
        expected_runnable_id: str,
        expected_runnable_generation_id: str,
        expected_browser_state: BrowserState,
        observed_last_activity_at: datetime,
    ) -> bool:
        """Release a terminal owner only while wrapper, generation, and activity identities match."""
        cached = self._browser_sessions.get(session_id)
        if (
            cached is None
            or cached.browser_state is not expected_browser_state
            or expected_runnable_id in app.BROWSER_MANAGER.live_session_runnable_ids()
            or stream_tombstone_holds_session_lease(expected_runnable_id, session_id)
        ):
            return False
        if not await self._detach_external_driver_of_owner(
            session_id, organization_id, expected_runnable_id, expected_runnable_generation_id
        ):
            return False
        armed_deadline = self._external_deadlines.get(session_id)
        released = await self.database.browser_sessions.release_persistent_browser_session(
            session_id,
            organization_id,
            expected_runnable_id=expected_runnable_id,
            expected_runnable_generation_id=expected_runnable_generation_id,
            observed_last_activity_at=observed_last_activity_at,
            allow_retirement_release=True,
        )
        if released is None:
            return False
        disarm_released_deadline(self._external_deadlines, session_id, armed_deadline)
        return True

    async def _detach_external_driver_of_owner(
        self,
        session_id: str,
        organization_id: str,
        expected_runnable_id: str | None,
        expected_runnable_generation_id: str | None,
    ) -> bool:
        """False keeps the lease: a driver that did not detach may still be attached when the next owner arrives."""
        cached = self._browser_sessions.get(session_id)
        if cached is None or not is_external_browser_state(cached.browser_state):
            return True
        row = await self.database.browser_sessions.get_persistent_browser_session(session_id, organization_id)
        if row is None or row.runnable_id is None:
            return True
        try:
            assert_runnable_owner(row, expected_runnable_id, expected_runnable_generation_id)
        except BrowserSessionOwnershipConflict:
            return True
        try:
            await cached.browser_state.detach_remote_driver()
        except Exception:
            LOG.warning(
                "Kept the external lease because its driver did not detach", session_id=session_id, exc_info=True
            )
            return False
        self._retire_browser_session(session_id, expected=cached, reason=BrowserRetirementReason.session_ending)
        return True

    async def _release_local_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        export_profile: bool | None = None,
        generate_browser_profile: bool = True,
    ) -> bool:
        """Tear down and drop this process's in-memory BrowserState for a session WITHOUT completing
        the shared DB row. Returns True iff a locally-held state was released.

        Shared by close_session (which completes the DB row afterward) and reconcile_local_sessions,
        whose row is already terminal in the DB — so this path must never close the row itself
        (that would be a redundant write on a completed row, or a NotFoundError on a deleted one).

        export_profile controls whether the profile is persisted at teardown:
        - None (close_session): re-read the row to honor a live opt-in toggle; fail OPEN on a
          missing/errored re-read so a transient blip never drops an opted-in / reuse profile.
        - bool (reconcile): the caller already resolved the opt-in from its own fresh, authoritative
          read of a terminal row, so honor it directly with no re-read — a soft-delete or error
          between the two reads can't flip the verdict into a fail-open export. True exports; False
          skips the snapshot/upload entirely."""
        browser_session = self._browser_sessions.get(browser_session_id)
        if browser_session and browser_session.organization_id != organization_id:
            LOG.warning(
                "Skipping in-memory browser session close for organization mismatch",
                organization_id=organization_id,
                cached_organization_id=browser_session.organization_id,
                session_id=browser_session_id,
            )
            return False
        if not browser_session:
            return False
        browser_session = self._retire_browser_session(
            browser_session_id,
            expected=browser_session,
            reason=BrowserRetirementReason.session_ending,
        )
        if browser_session is None:
            return False
        self._external_connect_locks.pop(browser_session_id, None)

        LOG.info(
            "Closing browser session",
            organization_id=organization_id,
            session_id=browser_session_id,
        )
        # Saved-profile replacement waits for clean teardown. A fresh remote session export can run now.
        browser_artifacts = browser_session.browser_state.browser_artifacts
        if (
            export_profile is not False
            and not browser_session.browser_state.profile_read_only
            and browser_artifacts.browser_session_dir
            and not browser_artifacts._seed_load_failed
        ):
            # Export-eligible paths snapshot session cookies before store_browser_profile copies
            # the dir; the later close() persist runs after this export, too late to land in the
            # archive. export_profile=False intentionally skips both the cookie snapshot and the
            # profile upload.
            try:
                await persist_session_cookies(
                    browser_session.browser_state.browser_context,
                    browser_artifacts.browser_session_dir,
                )
            except Exception:
                LOG.warning(
                    "Failed to persist browser-session cookies during close",
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                    exc_info=True,
                )
            if export_profile is None:
                # close_session: re-read the row to honor an update-while-alive opt-in toggle. Fail
                # open on a missing/errored re-read so a transient blip never drops an opted-in /
                # profile-reuse session's profile.
                should_export = True
                try:
                    persisted_session = await self.database.browser_sessions.get_persistent_browser_session(
                        browser_session_id, organization_id
                    )
                    should_export = persisted_session is None or persisted_session.should_export_profile()
                    generate_browser_profile = persisted_session is None or persisted_session.generate_browser_profile
                except Exception:
                    LOG.warning(
                        "Failed to read browser session opt-in flag; exporting profile to be safe",
                        browser_session_id=browser_session_id,
                        organization_id=organization_id,
                        exc_info=True,
                    )
            else:
                # reconcile already resolved the opt-in from its own fresh, authoritative read of a
                # terminal row; honor it directly with no re-read, so a soft-delete or transient error
                # between the two reads can never flip the verdict into a fail-open export.
                should_export = export_profile
            if should_export:
                try:
                    seed_id = browser_artifacts.applied_browser_profile_id
                    destination_id = export_profile_storage_id(
                        session_id=browser_session_id,
                        browser_profile_id=seed_id if isinstance(app.STORAGE, LocalStorage) else None,
                        generate_browser_profile=generate_browser_profile,
                    )
                    save = partial(
                        app.STORAGE.store_browser_profile,
                        organization_id=organization_id,
                        profile_id=destination_id,
                        directory=browser_artifacts.browser_session_dir,
                        require_encryption=browser_artifacts._seed_profile_encrypted,
                    )
                    if destination_id == seed_id:
                        # A writable durable legacy profile already receives the browser's changes in place.
                        browser_artifacts._profile_writeback = browser_artifacts._local_profile_reuse_save
                    elif browser_artifacts._local_profile_working_dir or (
                        seed_id
                        and not generate_browser_profile
                        and (browser_artifacts._seed_profile_encrypted or settings.SKYVERN_ENCRYPT_BROWSER_PROFILES)
                    ):
                        browser_artifacts._profile_writeback = save
                    else:
                        await save()
                except Exception:
                    LOG.exception(
                        "Failed to export browser session profile",
                        browser_session_id=browser_session_id,
                        organization_id=organization_id,
                    )
            else:
                LOG.info(
                    "Skipping browser profile export; session did not opt into profile generation",
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                )

        try:
            await browser_session.browser_state.close()
        except TargetClosedError:
            LOG.info(
                "Browser context already closed",
                organization_id=organization_id,
                session_id=browser_session_id,
            )
        except Exception:
            LOG.warning(
                "Error while closing browser session",
                organization_id=organization_id,
                session_id=browser_session_id,
                exc_info=True,
            )

        if browser_artifacts and browser_artifacts.video_artifacts:
            for video_artifact in browser_artifacts.video_artifacts:
                if video_artifact.video_path:
                    try:
                        video_path = Path(video_artifact.video_path)
                        if video_path.exists():
                            date = video_path.parent.name
                            await app.STORAGE.sync_browser_session_file(
                                organization_id=organization_id,
                                browser_session_id=browser_session_id,
                                artifact_type="videos",
                                local_file_path=str(video_path),
                                remote_path=video_path.name,
                                date=date,
                            )
                    except Exception:
                        LOG.exception(
                            "Failed to sync video recording",
                            browser_session_id=browser_session_id,
                            organization_id=organization_id,
                            video_path=video_artifact.video_path,
                        )

        if browser_session.cdp_port is not None:
            _release_cdp_port(browser_session.cdp_port)
        return True

    async def _close_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        reason: BrowserSessionCloseReason = BrowserSessionCloseReason.user_requested,
    ) -> None:
        disarm_external_deadline(self._external_deadlines, browser_session_id)
        released = await self._release_local_browser_session(organization_id, browser_session_id)
        if not released:
            LOG.info(
                "Browser session not found in memory, marking as deleted in database",
                organization_id=organization_id,
                session_id=browser_session_id,
            )

        try:
            await self.database.browser_sessions.record_persistent_browser_session_close_reason(
                browser_session_id, organization_id, reason.value
            )
        except Exception:
            LOG.warning(
                "Failed to record the close reason; the row will close on its terminal default",
                organization_id=organization_id,
                session_id=browser_session_id,
                exc_info=True,
            )
        await self.database.browser_sessions.close_persistent_browser_session(browser_session_id, organization_id)
        self._external_connect_locks.pop(browser_session_id, None)
        if settings.BROWSER_STREAMING_MODE == "cdp":
            await self.database.browser_sessions.archive_browser_session_address(browser_session_id, organization_id)

    async def close_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        reason: BrowserSessionCloseReason = BrowserSessionCloseReason.user_requested,
        wait_for_close_ack: bool = False,
    ) -> None:
        """Close a session while retaining cleanup ownership if its caller is cancelled."""
        cleanup_key = (organization_id, browser_session_id)
        cleanup_task = self._close_cleanup_tasks.get(cleanup_key)
        if cleanup_task is None:
            cleanup_task = asyncio.create_task(self._close_session(organization_id, browser_session_id, reason=reason))
            self._close_cleanup_tasks[cleanup_key] = cleanup_task
            self._retain_background_task(cleanup_task)

            def _release(finished: asyncio.Task[None]) -> None:
                if self._close_cleanup_tasks.get(cleanup_key) is finished:
                    self._close_cleanup_tasks.pop(cleanup_key, None)

            cleanup_task.add_done_callback(_release)
        await asyncio.shield(cleanup_task)

    async def close_all_sessions(self, organization_id: str) -> None:
        """Close all browser sessions for an organization."""
        browser_sessions = await self.database.browser_sessions.get_active_persistent_browser_sessions(organization_id)
        for browser_session in browser_sessions:
            await self.close_session(
                organization_id,
                browser_session.persistent_browser_session_id,
                reason=BrowserSessionCloseReason.shutdown,
            )

    async def cleanup_stale_sessions(self) -> None:
        """Close sessions left active by a previous process."""
        if settings.BROWSER_STREAMING_MODE != "cdp":
            return
        stale_sessions = await self.database.browser_sessions.get_uncompleted_persistent_browser_sessions()
        for db_session in stale_sessions:
            # A registration holds no process state, so a restart leaves it attachable until it expires.
            if db_session.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR:
                continue
            LOG.info(
                "Closing stale browser session from previous run",
                session_id=db_session.persistent_browser_session_id,
                organization_id=db_session.organization_id,
            )
            await self.database.browser_sessions.close_persistent_browser_session(
                db_session.persistent_browser_session_id, db_session.organization_id
            )
            await self.database.browser_sessions.archive_browser_session_address(
                db_session.persistent_browser_session_id, db_session.organization_id
            )

    def start_reaper(self) -> None:
        """Start the background loop that closes persistent sessions past their timeout.

        Idempotent; gated to the configs that launch in-process browsers (the same predicate
        create_session uses). Without it, an abandoned session expires in the DB but its in-process
        Chromium + ffmpeg recorder leak, since nothing else closes a session once it stops renewing.
        """
        interval_seconds = settings.PERSISTENT_SESSIONS_REAPER_INTERVAL_SECONDS
        launches_in_process_browsers = (
            settings.BROWSER_STREAMING_MODE == "cdp" or settings.BROWSER_TYPE == "cdp-connect"
        )
        if not launches_in_process_browsers or interval_seconds <= 0:
            return
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        task = asyncio.create_task(self._reap_expired_sessions_loop(interval_seconds))
        self._reaper_task = task
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        LOG.info("Persistent browser session reaper started", interval_seconds=interval_seconds)

    async def _reap_expired_sessions_loop(self, interval_seconds: int) -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.reap_expired_sessions()
            except Exception:
                LOG.exception("Browser session reaper pass failed")
            try:
                await self.reconcile_local_sessions()
            except Exception:
                LOG.exception("Browser session reconcile pass failed")

    async def _owning_run_is_active(self, runnable_id: str, runnable_type: str | None, organization_id: str) -> bool:
        """Whether the run occupying a session is still live, so the reaper must leave teardown to it.

        A run that dies before release_browser_session leaves runnable_id set forever; treating a
        terminal or missing owner as inactive lets the normal timeout+grace gate reclaim the session
        instead of skipping it forever. A resolvable owner whose lookup fails is treated as active,
        so a reap never races a run we could have proven live but couldn't reach.

        A runnable type we have no lookup for can't be resolved either way, so the only liveness
        signal left is process-local: a runnable holding a session here — mid-acquisition or leased —
        is still running (nothing renews a standalone script's session, so its run can outlive the
        timeout). Once that ends at the run's terminal boundary the session falls through to the
        caller's own gate — timeout+grace in the reaper, a terminal row in reconcile — rather than
        staying protected forever. A new runnable type that occupies a session must therefore either
        be resolvable here or report itself live there, or its runs are reaped mid-flight."""
        if runnable_type not in (RunType.workflow_run, PBS_TASK_RUNNABLE_TYPE):
            return runnable_id in app.BROWSER_MANAGER.live_session_runnable_ids()
        try:
            if runnable_type == PBS_TASK_RUNNABLE_TYPE:
                owner = await self.database.tasks.get_task(runnable_id, organization_id=organization_id)
            else:
                owner = await self.database.workflow_runs.get_workflow_run(
                    workflow_run_id=runnable_id,
                    organization_id=organization_id,
                )
        except Exception:
            LOG.warning(
                "Could not resolve owning run for persistent browser session; leaving it protected",
                runnable_id=runnable_id,
                runnable_type=runnable_type,
                organization_id=organization_id,
                exc_info=True,
            )
            return True
        if owner is None:
            return False
        return not owner.status.is_final()

    async def reap_expired_sessions(self) -> None:
        """Close the sessions this process holds whose timeout (plus grace) has elapsed via
        close_session, which tears down the context (stopping its ffmpeg recorder), syncs the
        recording, and releases the CDP port. One pass; already-completed rows are excluded."""
        now = datetime.now(timezone.utc)
        ember_session_ids = active_ember_session_ids()
        sessions = await self.database.browser_sessions.get_uncompleted_persistent_browser_sessions()
        for db_session in sessions:
            # Only reap browsers this process holds; completing another process's row would hide its leak.
            # An external registration holds nothing but its row, so any process may expire it.
            if db_session.persistent_browser_session_id not in self._browser_sessions and (
                db_session.browser_vendor != EXTERNAL_CDP_BROWSER_VENDOR
            ):
                continue
            # Leave sessions occupied by a still-live run to that run's own teardown. A run that died
            # before releasing occupancy leaves runnable_id set forever, so resolve the owner and let
            # an expired session with a terminal/missing owner fall through to the expiry gate below.
            if db_session.runnable_id is not None and await self._owning_run_is_active(
                db_session.runnable_id, db_session.runnable_type, db_session.organization_id
            ):
                continue
            # Leave sessions an active copilot turn is driving (no runnable_id and not renewed). Activity never
            # moves a registration's deadline, so a turn on one does not keep it open.
            if (
                db_session.persistent_browser_session_id in ember_session_ids
                and db_session.browser_vendor != EXTERNAL_CDP_BROWSER_VENDOR
            ):
                continue
            # Not-yet-started sessions are still launching.
            if db_session.started_at is None or db_session.timeout_minutes is None:
                continue
            started_at_utc = (
                db_session.started_at.replace(tzinfo=timezone.utc)
                if db_session.started_at.tzinfo is None
                else db_session.started_at
            )
            expires_at = started_at_utc + timedelta(minutes=float(db_session.timeout_minutes))
            if now < expires_at + timedelta(seconds=REAP_GRACE_SECONDS):
                continue
            LOG.info(
                "Reaping expired persistent browser session",
                session_id=db_session.persistent_browser_session_id,
                organization_id=db_session.organization_id,
            )
            try:
                await self.close_session(
                    db_session.organization_id,
                    db_session.persistent_browser_session_id,
                    reason=BrowserSessionCloseReason.expired,
                )
            except Exception:
                LOG.exception(
                    "Failed to reap expired persistent browser session",
                    session_id=db_session.persistent_browser_session_id,
                    organization_id=db_session.organization_id,
                )

    async def reconcile_local_sessions(self) -> None:
        """Release BrowserStates this process holds whose authoritative shared row is already
        completed/closed (or gone).

        reap_expired_sessions only scans uncompleted rows, so once another replica (or a
        renewal-failure/close-all/shutdown close) completes the shared persistent_browser_sessions
        row, this process's cached BrowserState + Playwright driver are never revisited and leak.
        This pass is bounded to the sessions THIS process holds — no global scan — and fails safe:
        a lookup error, a still-active/renewable row, a row a run still occupies, or an active
        copilot turn all leave the local state for a later pass rather than risk closing a live
        session. The DB row is authoritative for the closed/gone verdict, but the release is
        local-only: the row is already terminal, so completing it again is either redundant or an
        error."""
        ember_session_ids = active_ember_session_ids()
        for session_id, cached in list(self._browser_sessions.items()):
            if session_id in ember_session_ids:
                continue
            organization_id = cached.organization_id
            if organization_id is None:
                # Without a known org we can't do the authoritative org-scoped lookup; fail safe.
                continue
            try:
                db_session = await self.database.browser_sessions.get_persistent_browser_session(
                    session_id, organization_id
                )
            except Exception:
                LOG.warning(
                    "Failed to reconcile worker-local browser session against its shared row; "
                    "leaving it for a later pass",
                    session_id=session_id,
                    organization_id=organization_id,
                    exc_info=True,
                )
                continue
            # A run still occupies this row (runnable_id set): leave teardown to that run's own
            # cleanup — never yank a browser out from under a live task/workflow. But close only sets
            # completed_at/status without clearing runnable_id, and a completed row is invisible to
            # reap_expired_sessions, so resolve the owner the same way the reaper does and skip only a
            # still-live owner; a terminal/missing/unresolvable owner falls through to reclaim below.
            if (
                db_session is not None
                and db_session.runnable_id is not None
                and await self._owning_run_is_active(
                    db_session.runnable_id, db_session.runnable_type, db_session.organization_id
                )
            ):
                continue
            # Reclaim only on an authoritative terminal verdict: a completed/final row, or a missing
            # row (soft-deleted / gone — get_persistent_browser_session returns None, never on error).
            # A present, non-final, uncompleted row is still active/renewable; leave it to ordinary
            # expiration in reap_expired_sessions.
            if db_session is not None and db_session.completed_at is None and not is_final_status(db_session.status):
                continue
            LOG.info(
                "Reclaiming worker-local browser session whose shared row is completed or gone",
                session_id=session_id,
                organization_id=organization_id,
                row_present=db_session is not None,
            )
            try:
                # Resolve the profile opt-in from THIS authoritative read and pass the verdict, so the
                # release never re-reads: a missing/deleted row (db_session is None) can't confirm the
                # opt-in -> no export; an opted-out present row -> no export; an opted-in present row
                # -> export. This never persists an unknown/opted-out session's data and closes the
                # soft-delete race between reconcile's read and a second in-release read.
                should_export_profile = db_session is not None and db_session.should_export_profile()
                await self._release_local_browser_session(
                    organization_id,
                    session_id,
                    export_profile=should_export_profile,
                    generate_browser_profile=db_session is None or db_session.generate_browser_profile,
                )
            except Exception:
                LOG.exception(
                    "Failed to reclaim worker-local browser session",
                    session_id=session_id,
                    organization_id=organization_id,
                )

    @classmethod
    async def close(cls) -> None:
        """Close all browser sessions across all organizations."""
        LOG.info("Closing PersistentSessionsManager")
        if cls.instance:
            active_sessions = await cls.instance.database.browser_sessions.get_all_active_persistent_browser_sessions()
            for db_session in active_sessions:
                # A registration outlives this process: drop the handle, keep the row attachable after a restart.
                if db_session.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR:
                    await cls.instance.evict_cached_browser_state(
                        db_session.persistent_browser_session_id, db_session.organization_id, detach_remote_driver=True
                    )
                    continue
                await cls.instance.close_session(
                    db_session.organization_id,
                    db_session.persistent_browser_session_id,
                    reason=BrowserSessionCloseReason.shutdown,
                )
        LOG.info("PersistentSessionsManager is closed")
