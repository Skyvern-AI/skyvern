from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Literal, TypeGuard

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.exceptions import (
    BrowserSessionClosed,
    BrowserSessionExpired,
    BrowserSessionOwnershipConflict,
    BrowserSessionStartupTimeout,
    ExternalBrowserUnavailable,
    SkyvernHTTPException,
    get_user_facing_exception_message,
)
from skyvern.forge.sdk.db.utils import deserialize_proxy_location
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_session_timeouts import DEFAULT_TIMEOUT, lived_full_lifetime
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsReceipt
from skyvern.schemas.external_cdp import EXTERNAL_CDP_BROWSER_VENDOR
from skyvern.schemas.proxy_pinning import validate_proxy_session_id
from skyvern.schemas.runs import GeoTarget, ProxyLocation, ProxyLocationInput

LOG = structlog.get_logger(__name__)


BeforeSessionCommit = Callable[[AsyncSession, str], Awaitable[None]]


class PersistentBrowserSessionStatus(StrEnum):
    created = "created"
    running = "running"
    failed = "failed"
    completed = "completed"
    timeout = "timeout"
    retry = "retry"


API_BROWSER_SESSION_CREATED_BY = "api"


FINAL_STATUSES = (
    PersistentBrowserSessionStatus.completed,
    PersistentBrowserSessionStatus.failed,
    PersistentBrowserSessionStatus.timeout,
)


def is_final_status(status: str | None) -> bool:
    return status in FINAL_STATUSES


def resolve_terminal_status(status: str, close_reason: str | None) -> str:
    if close_reason == BrowserSessionCloseReason.download_drain_failed and is_final_status(status):
        return PersistentBrowserSessionStatus.failed.value
    if status == PersistentBrowserSessionStatus.completed and close_reason == BrowserSessionCloseReason.aborted:
        return PersistentBrowserSessionStatus.failed.value
    return status


def export_profile_storage_id(
    *,
    session_id: str,
    browser_profile_id: str | None,
    generate_browser_profile: bool,
) -> str:
    """Pure (cloud-dep-free) routing helper mapping a session to the storage id its profile archive is exported
    to and read from (pass the loaded profile id, or None when no profile loaded)."""
    if generate_browser_profile:
        return session_id
    return browser_profile_id or session_id


class PersistentBrowserType(StrEnum):
    MSEdge = "msedge"
    Chrome = "chrome"
    StealthChromium = "stealth-chromium"

    @classmethod
    def from_source_browser_type(cls, value: str) -> "PersistentBrowserType | None":
        try:
            return cls(value)
        except ValueError:
            return None


class Extensions(StrEnum):
    AdBlocker = "ad-blocker"
    CaptchaSolver = "captcha-solver"


FORCED_WORKFLOW_SESSION_RUNNABLE_TYPE = "forced_workflow_run"
SESSION_RETIREMENT_RUNNABLE_TYPE = "session_retirement"


class PersistentBrowserSession(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    persistent_browser_session_id: str
    organization_id: str
    runnable_type: str | None = None
    runnable_id: str | None = None
    runnable_generation_id: str | None = None
    download_run_id: str | None = None
    # Server-side only, like upstream_cdp_url below: the tab a released owner left current.
    current_target_id: str | None = Field(default=None, repr=False)
    browser_address: str | None = None
    ip_address: str | None = None
    # Server-side only: the upstream CDP endpoint and the adapter that dials it. browser_address
    # remains the client-facing proxy URL. These must never reach a client or a log —
    # BrowserSessionResponse.from_browser_session is the allowlist that enforces the former.
    upstream_cdp_url: str | None = Field(default=None, repr=False)
    browser_vendor: str | None = None
    # The upstream provider's own id for this browser. Server-side only, under the same allowlist
    # as the two fields above. It is the sole handle for terminating a session out of band, so the
    # orphan reaper reads it off the row after the process that created the session is gone.
    browser_id: str | None = None
    status: str | None = None
    timeout_minutes: int | None = None
    proxy_location: ProxyLocationInput = None
    proxy_session_id: str | None = None
    instance_type: str | None = None
    vcpu_millicores: int | None = None
    memory_mb: int | None = None
    duration_ms: int | None = None
    compute_cost: Decimal | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    last_activity_at: datetime | None = None
    close_requested_at: datetime | None = None
    cdp_unreachable_at: datetime | None = None
    claimed_at: datetime | None = None
    close_reason: str | None = None
    created_by: str | None = None
    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None
    extensions: list[Extensions] | None = None
    browser_type: PersistentBrowserType | None = None
    browser_profile_id: str | None = None
    generate_browser_profile: bool = False
    bound_workflow_permanent_id: str | None = None
    bound_key: str | None = None
    browser_settings: BrowserSettings | None = None
    browser_settings_receipt: BrowserSettingsReceipt | None = None
    # The workflow run whose own setup created this session; never set for a session a caller attaches.
    created_for_workflow_run_id: str | None = None
    # The workflow a Copilot chat provisioned this browser for.
    created_for_workflow_permanent_id: str | None = None
    # False once a requested browser_profile_id failed to load at launch (fell back to a fresh profile),
    # so teardown exported under the session id rather than the bp_ id.
    browser_profile_loaded: bool = True
    # Loads browser_profile_id but saves nothing at teardown, under either the bp_ or the session id.
    profile_read_only: bool = False
    # Keyed digest of the egress IP probed at launch; server-side only, never on BrowserSessionResponse.
    exit_identity_digest: str | None = None

    @property
    def is_browser_ready(self) -> bool:
        """Whether a browser exists for this session and can be connected to.

        Keyed on upstream_cdp_url and NOT on browser_address: a client-facing address can be
        minted when the session is created, before anything is provisioned, so its presence says
        only that an address was issued. The session worker writes this column in the same call
        that starts the session clock, which is what makes it the readiness signal.
        """
        return bool(self.upstream_cdp_url)

    @field_validator("proxy_location", mode="before")
    @classmethod
    def deserialize_proxy_location_field(cls, value: object) -> object:
        if isinstance(value, str):
            return deserialize_proxy_location(value, raise_on_invalid_geo_target=True)
        return value

    @field_validator("proxy_session_id")
    @classmethod
    def validate_proxy_session_id_field(cls, value: str | None) -> str | None:
        return validate_proxy_session_id(value)

    def should_export_profile(self) -> bool:
        """A session persists its profile at teardown only when it opted in or is reusing a saved profile.

        A reuse session (browser_profile_id set) must always re-export so the updated session-cookie
        sidecar survives; gating it off would silently log the profile out on the next reuse.
        """
        return not self.profile_read_only and bool(self.generate_browser_profile or self.browser_profile_id)


def is_external_cdp_session(browser_session: PersistentBrowserSession | None) -> TypeGuard[PersistentBrowserSession]:
    return browser_session is not None and browser_session.browser_vendor == EXTERNAL_CDP_BROWSER_VENDOR


def seconds_until_external_deadline(browser_session: PersistentBrowserSession) -> float:
    """The deadline is fixed at registration: activity never extends it."""
    started_at = browser_session.started_at or browser_session.created_at
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    deadline = started_at + timedelta(minutes=browser_session.timeout_minutes or DEFAULT_TIMEOUT)
    return (deadline - datetime.now(timezone.utc)).total_seconds()


def is_external_cdp_session_expired(browser_session: PersistentBrowserSession) -> bool:
    return seconds_until_external_deadline(browser_session) <= 0


def is_external_cdp_session_open(browser_session: PersistentBrowserSession) -> bool:
    return (
        browser_session.completed_at is None
        and not is_final_status(browser_session.status)
        and bool(browser_session.upstream_cdp_url)
    )


def assert_runnable_owner(
    browser_session: PersistentBrowserSession,
    expected_runnable_id: str | None,
    expected_runnable_generation_id: str | None,
) -> None:
    if expected_runnable_id is not None and (
        browser_session.runnable_id != expected_runnable_id
        or (
            expected_runnable_generation_id is not None
            and browser_session.runnable_generation_id != expected_runnable_generation_id
        )
    ):
        raise BrowserSessionOwnershipConflict(browser_session.persistent_browser_session_id)


def unusable_browser_session_error(
    session: PersistentBrowserSession,
    *,
    refused_at_submission: bool = False,
    submission_path: Literal["workflow_run", "task_v1", "task_v2"] | None = None,
) -> SkyvernHTTPException | None:
    """The error a run sent to this session fails (or, at submission, is refused) with, or None while it is usable.

    The single source for both run submission and the session managers' lease, so the two cannot disagree."""
    ended = (
        is_final_status(session.status) or session.completed_at is not None or session.close_requested_at is not None
    )
    # A registration past its fixed deadline is expired before the deadline watcher closes its row.
    expired_open_registration = (
        not ended and is_external_cdp_session(session) and is_external_cdp_session_expired(session)
    )
    if not ended and not expired_open_registration:
        return None
    session_id = session.persistent_browser_session_id
    timed_out = session.status == PersistentBrowserSessionStatus.timeout
    error: SkyvernHTTPException
    if timed_out and session.started_at is None:
        error = BrowserSessionStartupTimeout(session_id)
    # A session that reaches its lifetime ends with status timeout, or is closed as completed with close reason
    # expired, a reason a retirement can also stamp before the lifetime is up.
    elif (
        timed_out
        or expired_open_registration
        or (
            session.close_reason == BrowserSessionCloseReason.expired
            and lived_full_lifetime(
                started_at=session.started_at, ended_at=session.completed_at, timeout_minutes=session.timeout_minutes
            )
        )
    ):
        error = BrowserSessionExpired(
            session_id,
            started_at=session.started_at,
            ended_at=session.completed_at,
            timeout_minutes=session.timeout_minutes,
            created_by=session.created_by,
            bound=session.bound_key is not None or session.bound_workflow_permanent_id is not None,
            refused_at_submission=refused_at_submission,
            registered=is_external_cdp_session(session),
        )
    else:
        error = BrowserSessionClosed(
            session_id,
            reason=f"is no longer usable (status: {session.status})",
            registered=is_external_cdp_session(session),
        )
    if refused_at_submission:
        LOG.warning(
            "browser_session_run_refused",
            error_code=error.error_code,
            browser_session_id=session_id,
            submission_path=submission_path,
        )
    return error


def lost_external_browser_error(session: PersistentBrowserSession | None) -> SkyvernHTTPException:
    """Why a run lost a registered external browser: the registration's own end if it has one, else the browser."""
    ended = unusable_browser_session_error(session) if session is not None else None
    return ended or ExternalBrowserUnavailable.lost()


def external_browser_failure_reason(session: PersistentBrowserSession | None, *, browser_connected: bool) -> str | None:
    """The failure reason a run on a registered external browser records; None for any other session or while usable."""
    if not is_external_cdp_session(session):
        return None
    if browser_connected and unusable_browser_session_error(session) is None:
        return None
    return get_user_facing_exception_message(lost_external_browser_error(session))


class FreshExitOutcome(StrEnum):
    distinct_verified = "distinct_verified"
    no_alternate = "no_alternate"
    pin_conflict = "pin_conflict"


class NoAlternateReason(StrEnum):
    unsupported = "unsupported"
    prior_not_found = "prior_not_found"
    scope_mismatch = "scope_mismatch"
    profile_unavailable = "profile_unavailable"
    direct = "direct"
    custom_proxy = "custom_proxy"
    prior_exit_unknown = "prior_exit_unknown"
    same_exit = "same_exit"
    exit_unverified = "exit_unverified"
    close_failed = "close_failed"


class FreshExitReceipt(BaseModel):
    """Exit ids are opaque keyed digests. ``verified`` means the two exits differed when each browser launched."""

    outcome: FreshExitOutcome
    reason: NoAlternateReason | None = None
    prior_browser_session_id: str
    new_browser_session_id: str | None = None
    prior_exit_id: str | None = None
    new_exit_id: str | None = None
    verified: bool = False
    proxy_location: ProxyLocation | GeoTarget | None = None
    browser_profile_id: str | None = None
    profile_read_only: bool = False


class AddressablePersistentBrowserSession(PersistentBrowserSession):
    browser_address: str
