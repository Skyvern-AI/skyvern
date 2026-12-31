from __future__ import annotations

import asyncio
import functools
import os
import time
import weakref
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NoReturn, TypedDict

import structlog

from skyvern.config import settings
from skyvern.constants import BROWSER_CLOSE_TIMEOUT
from skyvern.exceptions import (
    BrowserSessionOwnershipConflict,
    CredentialUseRefused,
    FailedToNavigateToUrl,
    MissingBrowserState,
    MissingBrowserStateForBrowserSession,
    MissingOrganizationForBrowserSession,
    SkyvernException,
    WorkflowAttemptDispatchSuperseded,
)
from skyvern.forge import app
from skyvern.forge.sdk.api.files import resolve_run_download_id
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.id import WORKFLOW_RUN_PREFIX
from skyvern.forge.sdk.executor.run_liveness import (
    RunOwner,
    is_displaced_owner,
    is_newer_live_owner,
    is_registered_owner,
    is_superseded_owner,
    run_owner,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    PersistentBrowserSession,
    is_external_cdp_session,
    lost_external_browser_error,
)
from skyvern.forge.sdk.schemas.tasks import Task
from skyvern.forge.sdk.streaming.registries import (
    _ClosingStreamState,
    complete_owned_stream_teardown,
    complete_stream_teardown,
    mark_stream_closing,
    pending_deferred_close_params,
    release_stream_closing,
    set_deferred_close_params,
    stream_ref_active,
)
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun
from skyvern.schemas.browser_settings import BrowserSettingsSource, requested_timezone_id
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput, read_browser_type
from skyvern.utils.redacted_input_values import scrub_redacted_values_from_har
from skyvern.utils.run_data_scrub import scrub_shared_console_log
from skyvern.utils.secret_redaction import REDACTION_FAILED_STUB
from skyvern.webeye.browser_acquisition_sample import (
    FALLBACK_TARGET_CLASSICAL_ENGINE,
    browser_acquisition_scope,
    note_fallback_target,
)
from skyvern.webeye.browser_artifacts import DownloadBinding, RecordingPrefixSnapshot, VideoArtifact
from skyvern.webeye.browser_engine import (
    BrowserEngineBootstrapError,
    BrowserEngineContext,
    BrowserEngineSelection,
    resolve_browser_engine,
)
from skyvern.webeye.browser_factory import (
    BrowserContextFactory,
    MachineBrowserAttach,
    machine_browser_for_run,
    rebind_download_dir,
)
from skyvern.webeye.browser_manager import BrowserCleanupResult, BrowserManager, SupersededRunClaim
from skyvern.webeye.browser_runtime_events import (
    AcquireMode,
    BrowserRuntimeLogContext,
    browser_runtime_log_context,
    log_browser_acquisition_failure,
    with_acquired_browser_runtime,
)
from skyvern.webeye.browser_settings_receipts import (
    is_final_receipt,
    measure_timezone_receipt,
    record_session_timezone_receipt,
)
from skyvern.webeye.browser_state import BrowserState, failed_start_reaches_model, raise_if_browser_connection_lost
from skyvern.webeye.cdp_frame_publisher import (
    CDPFramePublisher,
    stream_key_for_task,
    stream_key_for_workflow_run,
)
from skyvern.webeye.dialog_handler import (
    clear_context_run_dialog_policies,
    clear_run_dialog_policies,
    retain_run_dialog_policies,
)
from skyvern.webeye.display_recorder import (
    DisplayRecorder,
    stop_display_recorders_for_owner,
)
from skyvern.webeye.persistent_sessions_manager import PBS_TASK_RUNNABLE_TYPE
from skyvern.webeye.real_browser_state import RealBrowserState, is_external_browser_state
from skyvern.webeye.redacted_screen_mask import mask_redacted_values_on_screen
from skyvern.webeye.run_network_recording import (
    RunNetworkRecording,
    drop_run_recording,
    finish_run_recording,
    record_run_in_open_browser,
)
from skyvern.webeye.session_cookies import persist_session_cookies
from skyvern.webeye.video_utils import prepare_recording_for_upload

if TYPE_CHECKING:
    from playwright.async_api import Page

    from skyvern.forge.sdk.schemas.persistent_browser_sessions import PersistentBrowserType

LOG = structlog.get_logger()


@contextmanager
def _credential_use_refusal() -> Iterator[None]:
    try:
        yield
    except PermissionError as exc:
        raise CredentialUseRefused(*exc.args) from exc


class _BrowserStateGenerationKwargs(TypedDict, total=False):
    expected_runnable_generation_id: str


def to_persistent_session_browser_type(browser_type_value: str | None) -> PersistentBrowserType | None:
    """Adapter at the persistent-session runtime boundary.

    Maps the independent workflow/run ``BrowserType`` value into the PBS ``PersistentBrowserType``
    runtime representation for persistent-session allocation. This is the one sanctioned conversion
    point: the workflow/run domain never references ``PersistentBrowserType`` as its own type — it
    passes its value through here. An unknown value or ``None`` returns ``None`` so the session keeps
    the current routing behavior. The two enums stay distinct (value parity is guarded by tests).
    """
    from skyvern.forge.sdk.schemas.persistent_browser_sessions import PersistentBrowserType

    if not browser_type_value:
        return None
    return PersistentBrowserType.from_source_browser_type(str(browser_type_value))


# The cloud-only registry key under which the dynamic-browser creator is registered. Its presence is
# the runtime capability that can actually honor a workflow/run browser_type selection (cloud dynamic
# lane, or a cloud fixed-worker whose compliance wrapper reroutes there). Absent on OSS/self-host.
_CLOUD_DYNAMIC_BROWSER_TYPE = "dynamic-browser"


def runtime_supports_browser_type_selection() -> bool:
    """Whether this runtime can honor an explicit workflow/run browser_type selection — i.e. the
    cloud dynamic-browser creator is registered (cloud dynamic lane, or a cloud fixed-worker whose
    compliance wrapper reroutes there). False on OSS/self-host. Reads the registry without mutating it;
    it is the single source of truth for both the fail-closed guard and the options endpoint."""
    return BrowserContextFactory._creators.get(_CLOUD_DYNAMIC_BROWSER_TYPE) is not None


class SelectedBrowserTypeUnsupportedError(SkyvernException):
    """A recognized workflow/run browser_type was selected on a runtime with no dynamic-browser
    capability to honor it (OSS/self-host). Fail closed instead of silently launching the fixed
    global browser and ignoring the selection."""

    def __init__(self, browser_type: str) -> None:
        super().__init__(
            f"browser_type={browser_type!r} is not supported by this runtime: it has no dynamic-browser "
            "capability to honor an explicit engine selection. Remove the browser_type setting or run on "
            "Skyvern Cloud."
        )


def ensure_runtime_supports_browser_type(browser_type: str | None) -> None:
    """Fail fast at API ingress: reject a browser_type this runtime cannot honor before any workflow or
    run is persisted, instead of accepting it and only raising SelectedBrowserTypeUnsupportedError at
    launch (200-on-create, then every run fails). No-op when unset or when the runtime supports an
    explicit selection — the same predicate the launch-time guard and the options endpoint use."""
    if browser_type is not None and not runtime_supports_browser_type_selection():
        raise SelectedBrowserTypeUnsupportedError(str(browser_type))


_WORKFLOW_RUN_KEY_PREFIX = f"{WORKFLOW_RUN_PREFIX}_"

# Matched to the CDP proxy's own stamp throttle: the idle budget it feeds is minutes (MIN_TIMEOUT is
# 5), so a stamp this stale still resolves the session active.
SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS = 30.0

# Only driver/transport-level CDP drops trigger the cached-PBS evict + reconnect path.
# Playwright also surfaces page/context-only closes ("Target page, context or browser
# has been closed") with text that overlaps a transport drop; treating those as cached
# CDP drops would tear down a healthy PBS over a recoverable page-level state.
_CACHED_CDP_DROP_ERROR_SUBSTRINGS = ("Connection closed while reading from the driver",)


def _is_cached_cdp_drop_error(exc: FailedToNavigateToUrl) -> bool:
    message = exc.error_message or ""
    return any(needle in message for needle in _CACHED_CDP_DROP_ERROR_SUBSTRINGS)


# A bounded, read-only probe confirms an inherited browser's transport is really alive before
# the same-context (#14311) recovery runs new_page() on it. Kept small so the rare page-less
# inheritance path never stalls; a live cookies() round-trip returns well under this.
_INHERITED_BROWSER_LIVENESS_PROBE_TIMEOUT_SECONDS = 5.0

# Closed-transport signatures matched by message substring and by type NAME, never by imported
# class identity: scripts/patch_browser.sh rewrites playwright -> patchright for the agent image
# but not for cloud/persistent_browsers, so the two packages expose distinct TargetClosedError
# classes (see skyvern/webeye/cdp_frame_publisher.py for the same name-based matching).
_CLOSED_TRANSPORT_ERROR_SUBSTRINGS = (
    "Connection closed while reading from the driver",
    "Target page, context or browser has been closed",
    "Target closed",
    "Browser closed",
)
_CLOSED_TRANSPORT_ERROR_TYPE_NAMES = ("TargetClosedError",)


def _is_closed_transport_error(exc: BaseException) -> bool:
    if type(exc).__name__ in _CLOSED_TRANSPORT_ERROR_TYPE_NAMES:
        return True
    message = str(exc)
    return any(needle in message for needle in _CLOSED_TRANSPORT_ERROR_SUBSTRINGS)


async def _inherited_browser_transport_alive(browser_state: BrowserState) -> bool:
    """Truthfully classify an inherited, page-less browser as connected before same-context recovery.

    ``is_connected()`` only inspects cached client-side flags, so a driver/CDP transport that died
    with no I/O since (a long sequential-gate wait, a reaped remote browser, a NAT/LB idle timeout,
    a TCP half-close) still reports connected. Confirm with one bounded, read-only round-trip:
    a genuinely live tab-less context answers and is reused (preserving cookies/session), while a
    dead transport is classified disconnected here and routed to the existing fresh-browser path,
    instead of crashing the #14311 ``new_page()`` recovery with
    "Connection closed while reading from the driver" (SKY-13389).
    """
    if not browser_state.is_connected():
        return False
    context = browser_state.browser_context
    if context is None:
        return False
    driver = browser_state.pw
    try:
        async with asyncio.timeout(_INHERITED_BROWSER_LIVENESS_PROBE_TIMEOUT_SECONDS):
            await context.cookies()
    except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
        # Process-control signals are never a browser-liveness verdict — propagate untouched.
        raise
    except (asyncio.TimeoutError, TimeoutError):
        browser_state.record_connection_probe_failure(context, driver, timed_out=True)
        LOG.info("Inherited browser liveness probe timed out; treating browser as disconnected")
        return False
    except Exception as exc:
        # Only a genuinely closed transport counts as disconnected; anything else is an unexpected
        # programming error that must not be silently swallowed into a fresh-browser fallback.
        if _is_closed_transport_error(exc):
            browser_state.record_connection_probe_failure(context, driver)
            LOG.info(
                "Inherited browser liveness probe hit a closed transport; treating browser as disconnected",
                error=str(exc),
            )
            return False
        raise
    return True


async def _rebind_pbs_download_dir(
    browser_state: BrowserState,
    download_run_id: str,
    browser_session_id: str,
) -> None:
    if DownloadBinding.is_session_owned(browser_state.browser_artifacts.download_binding):
        # Provider-owned remote binding: preserve the provider-selected destination. Re-pointing to a
        # run-scoped dir would overwrite it, so skip the rebind.
        LOG.info(
            "Skipping download-dir rebind: preserving provider-selected destination",
            browser_session_id=browser_session_id,
            download_run_id=download_run_id,
        )
        return
    browser_context = browser_state.browser_context
    if browser_context is None:
        return
    try:
        adopted_browser = browser_context.browser
        rebind_page = None if adopted_browser is not None else await browser_state.get_working_page()
        if adopted_browser is None and rebind_page is None:
            return
        if getattr(browser_context, "_skyvern_download_run_id", None) == download_run_id:
            return
        # Not gated on the interceptor: a Skyvern-hosted context has none, and rebind_download_dir
        # is what repoints its Browser.setDownloadBehavior off the session-scoped connect-time path.
        if adopted_browser is not None:
            await rebind_download_dir(adopted_browser, run_id=download_run_id)
        else:
            await rebind_download_dir(None, run_id=download_run_id, page=rebind_page)
        browser_context._skyvern_download_run_id = download_run_id  # type: ignore[attr-defined]
    except Exception:
        LOG.warning(
            "Failed to rebind download dir on adopted browser session",
            browser_session_id=browser_session_id,
            download_run_id=download_run_id,
            exc_info=True,
        )


async def _record_session_profile_receipt(
    browser_state: BrowserState,
    *,
    browser_session_id: str,
    workflow_run: WorkflowRun,
    browser_profile_id: str,
) -> None:
    if browser_state.browser_artifacts.applied_browser_profile_id is not None:
        return
    session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, workflow_run.organization_id)
    # Kept out of applied_browser_profile_id because whole-dir write-back trusts that field and this state's
    # local dir does not hold the remote profile; only sign-in failure tagging reads this receipt.
    if (
        session is not None
        and session.created_for_workflow_run_id == workflow_run.workflow_run_id
        and session.profile_read_only
        and session.browser_profile_loaded
        and session.browser_profile_id == browser_profile_id
    ):
        browser_state.browser_artifacts.session_loaded_browser_profile_id = browser_profile_id


def _retain_run_dialog_answers(
    browser_state: BrowserState,
    workflow_run_id: str | None,
    parent_workflow_run_id: str | None = None,
    live_run_ids: Iterable[str] = (),
) -> None:
    if browser_state.browser_context is None:
        return
    context = skyvern_context.current()
    retain_run_dialog_policies(
        browser_state.browser_context,
        (
            workflow_run_id,
            parent_workflow_run_id,
            context.root_workflow_run_id if context else None,
            *live_run_ids,
        ),
    )


def _recording_run_id(workflow_run_id: str | None, task_id: str | None) -> str | None:
    context = skyvern_context.current()
    # The caller of inline actions uses the browser between them, so each action has a recording of its own.
    if context and context.recorded_task_id:
        return context.recorded_task_id
    contexts = app.WORKFLOW_CONTEXT_MANAGER
    # A nested Task V2 run has no clean-up of its own, so the run that started it stores its traffic.
    if workflow_run_id and context and context.task_v2_id and contexts.has_workflow_run_context(workflow_run_id):
        return contexts.get_workflow_run_context(workflow_run_id).parent_workflow_run_id or workflow_run_id
    return workflow_run_id or task_id


async def _bind_browser_run(
    browser_state: BrowserState,
    workflow_run_id: str | None,
    *,
    organization_id: str | None,
    task_id: str | None = None,
    browser_session_id: str | None = None,
    acquire: bool = True,
) -> None:
    app.WORKFLOW_CONTEXT_MANAGER.note_browser_use(browser_state, workflow_run_id)
    if acquire:
        browser_state.bind_runtime_event_context(
            BrowserRuntimeLogContext.for_run(
                workflow_run_id=workflow_run_id, task_id=task_id, browser_session_id=browser_session_id
            )
        )
    attached = isinstance(browser_state, RealBrowserState) and browser_state.release_driver_on_close
    run_id = _recording_run_id(workflow_run_id, task_id)
    if run_id and (browser_session_id or attached):
        context = skyvern_context.current()
        if context and context.recorded_task_id:
            # A block inside the action gets a browser again, but the action has only one recording.
            browser_state = context.recorded_browser_state = context.recorded_browser_state or browser_state
        await record_run_in_open_browser(browser_state, run_id, organization_id)


async def _on_browser_state_acquired(
    browser_state: BrowserState,
    workflow_run_id: str | None,
    parent_workflow_run_id: str | None = None,
    live_run_ids: Iterable[str] = (),
    *,
    organization_id: str | None,
    task_id: str | None = None,
    browser_session_id: str | None = None,
    acquire: bool = True,
    handoff: bool = False,
    manager: RealBrowserManager,
) -> BrowserState:
    browser_context = browser_state.browser_context
    if browser_context is not None:
        _retain_run_dialog_answers(browser_state, workflow_run_id, parent_workflow_run_id, live_run_ids)
        await app.AGENT_FUNCTION.on_browser_context_acquired(browser_context, workflow_run_id)
        await mask_redacted_values_on_screen(browser_context, (workflow_run_id, parent_workflow_run_id, *live_run_ids))
    if manager.is_local_browser_state_retired(browser_state):
        raise MissingBrowserState("Local browser driver is retiring")
    if handoff:
        # The run still bound to this browser owns any loss latched up to here; rebinding would hide it.
        raise_if_browser_connection_lost(browser_state, workflow_run_id=workflow_run_id)
    if acquire:
        await _bind_browser_run(
            browser_state,
            workflow_run_id,
            organization_id=organization_id,
            task_id=task_id,
            browser_session_id=browser_session_id,
        )
        browser_state.record_browser_acquisition("reuse")
    return browser_state


async def _hand_over_failed_start(
    error: FailedToNavigateToUrl,
    browser_state: BrowserState,
    on_failed_start: Callable[[FailedToNavigateToUrl], None] | None,
) -> bool:
    """Whether a start URL that did not load went to on_failed_start, so the browser finishes setting up."""
    if on_failed_start is None or not await failed_start_reaches_model(error, browser_state):
        return False
    on_failed_start(error)
    return True


async def _navigate_start(
    browser_state: BrowserState,
    page: Page,
    url: str,
    on_failed_start: Callable[[FailedToNavigateToUrl], None] | None,
) -> None:
    """Open a start URL on an existing page, handing an ordinary failure to on_failed_start. A dropped CDP
    connection is re-raised: the caller reconnects or fails the run, since the model has no browser to act in."""
    try:
        await browser_state.navigate_to_url(page=page, url=url)
    except FailedToNavigateToUrl as start_error:
        if _is_cached_cdp_drop_error(start_error) or not await _hand_over_failed_start(
            start_error, browser_state, on_failed_start
        ):
            raise


def _merge_proxy_session_headers(
    extra_http_headers: dict[str, str] | None,
    proxy_session_id: str | None,
) -> dict[str, str] | None:
    if not proxy_session_id:
        return extra_http_headers
    return app.AGENT_FUNCTION.merge_proxy_session_extra_http_headers(extra_http_headers, proxy_session_id)


def _session_created_for_run(session: PersistentBrowserSession, workflow_run: WorkflowRun) -> bool:
    if session.created_for_workflow_run_id == workflow_run.workflow_run_id:
        return True
    # A run requesting a timezone resolves a timezone-partitioned reuse key, so a session bound to that key was
    # launched for this workflow version's settings.
    return (
        workflow_run.reuse_bound_key is not None
        and session.bound_workflow_permanent_id == workflow_run.workflow_permanent_id
        and session.bound_key == workflow_run.reuse_bound_key
    )


async def _record_run_timezone_receipt(
    workflow_run: WorkflowRun,
    browser_state: BrowserState,
    *,
    browser_session_id: str | None,
    inherited: bool,
    session: PersistentBrowserSession | None = None,
) -> None:
    """Parent, caller-supplied, and address-dialed browsers are existing sessions whose request went unapplied."""
    requested = requested_timezone_id(workflow_run.browser_settings)
    if requested is None or is_final_receipt(workflow_run.browser_settings_receipt):
        return
    try:
        created_for_run = not inherited and not workflow_run.browser_address
        if created_for_run and browser_session_id:
            if session is None:
                session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
                    browser_session_id, workflow_run.organization_id
                )
            created_for_run = session is not None and _session_created_for_run(session, workflow_run)
        source = BrowserSettingsSource.workflow_version if created_for_run else BrowserSettingsSource.existing_session
        receipt = await measure_timezone_receipt(await browser_state.get_working_page(), requested, source)
        await app.DATABASE.workflow_runs.record_workflow_run_browser_settings_receipt(
            workflow_run.workflow_run_id, workflow_run.organization_id, receipt
        )
    except Exception:
        LOG.warning(
            "Failed to record the workflow run timezone receipt",
            workflow_run_id=workflow_run.workflow_run_id,
            exc_info=True,
        )


def _resolve_stream_key(*, workflow_run_id: str | None, task_id: str | None) -> str | None:
    """Pick the stream key that the API-side WebSocket polls for this entity.

    Workflow-run streams always read ``{workflow_run_id}.png``; task streams use
    that same key when the task belongs to a workflow run, and fall back to
    ``{task_id}.png`` only for standalone tasks. See
    ``skyvern/forge/sdk/routes/streaming/screenshot.py``.
    """
    if workflow_run_id:
        return stream_key_for_workflow_run(workflow_run_id)
    if task_id:
        return stream_key_for_task(task_id)
    return None


def canonical_run_key(
    *,
    workflow_run_id: str | None = None,
    task_id: str | None = None,
    script_id: str | None = None,
) -> str | None:
    """The one stable key a logical run's engine selection is pinned under. ``workflow_run_id`` wins
    so a workflow-owned task and its workflow share a single selection owner (never two). Returns
    None when the run has no durable identity (e.g. a standalone script with no id), in which case
    the resource is ephemeral and its engine is not pinned/cached."""
    return workflow_run_id or task_id or script_id


class _EngineSelectionOwner:
    """Per-run single-flight owner of the pinned engine selection.

    The resolution runs inside a shared ``asyncio.Task``: concurrent first acquisitions for one run
    await the same task and receive the same frozen selection. Waiters await it through
    ``asyncio.shield`` (see ``get_or_resolve_engine_selection``); the shield is what keeps one waiter's
    cancellation from aborting the shared resolution — awaiting a task WITHOUT shielding would propagate
    the waiter's cancellation to it. The resolved value lives on THIS owner object, not a bare per-key
    dict, so a resolver whose owner was already dropped by terminal cleanup cannot resurrect the run's
    selection — its result is simply unreferenced. ``terminal`` is set by ``_drop_engine_owner`` before it
    cancels the resolver: it marks the owner as being torn down so a same-key acquisition waits it out
    instead of starting a second resolver, and so the done-callback evicts it whatever the outcome.
    """

    __slots__ = ("task", "terminal")

    def __init__(self, task: asyncio.Future[BrowserEngineSelection]) -> None:
        # A resolver Task (single-flight) or an already-resolved Future (a guarded-repinned effective
        # selection). Both satisfy the await/shield/done/cancel surface waiters use.
        self.task = task
        self.terminal = False


@dataclass(eq=False)
class _RunPublication:
    browser_state: BrowserState
    # The execution that published or last adopted this run's lookup entry; None when unknown.
    owner: RunOwner | None
    # This execution created the browser for the run alone, so it may close it, not only unpublish it.
    exclusive: bool
    # Task keys aliased to this browser for this run, so a shared browser's other run keeps its own aliases.
    task_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _PersistentSessionLease:
    session_id: str
    organization_id: str
    # Only a runnable that owns the session may create a cleanup lease.
    runnable_id: str
    browser_state: BrowserState
    runnable_generation_id: str | None = None


class RealBrowserManager(BrowserManager):
    def __init__(self) -> None:
        self.pages: dict[str, BrowserState] = {}
        # Engine pinned per logical run, keyed by run id (workflow_run_id / task_id / script_id) via a
        # per-key single-flight owner. Resolved once at the first browser-resource creation for a run
        # and reused for every later resource/recreation in that run, so recreation can never
        # re-resolve to a different engine (e.g. after a flag change). Dropped — with its in-flight
        # resolution cancelled — when the run's browser state is cleaned up.
        self._engine_owners: dict[str, _EngineSelectionOwner] = {}
        # The runnable identity accepted by begin_session, carried unchanged into teardown. Cleanup
        # reads this lease instead of reconstructing identity from Task/Workflow fields.
        self._persistent_session_leases: dict[str, _PersistentSessionLease] = {}
        # The execution that published or last adopted each run's browser entry, and that stored each run's lease.
        # A superseded execution may dispose of only what it still owns here; an unknown owner disposes nothing.
        self._run_publications: dict[str, _RunPublication] = {}
        # Exclusive browsers a registered successor published over; only their own superseded owner claims them.
        self._displaced_run_publications: dict[str, list[_RunPublication]] = {}
        self._session_lease_owners: dict[str, tuple[_PersistentSessionLease, RunOwner | None]] = {}
        # Browsers a superseded execution is closing, so an acquisition holding one across an await cannot republish it.
        self._retired_browser_states: weakref.WeakSet[BrowserState] = weakref.WeakSet()
        # Runnables between begin_session and their lease, refcounted by runnable id. Occupancy is
        # published first and occupy does not extend the session's timeout, so without this a
        # reused-but-expired session is unprotected for the whole attach. Refcounts keep overlapping
        # acquisitions for the same owner live until their last span exits.
        self._acquiring_session_runnables: dict[str, int] = {}
        # CDP frame publishers keyed by stream key (``{wr}.png`` / ``{task}.png``).
        self._frame_publishers: dict[str, CDPFramePublisher] = {}
        # Serializes the check/create/start/store/register sequence in
        # ``_start_frame_publisher`` so concurrent attaches for one stream key
        # cannot orphan a publisher loop.
        self._publisher_lock = asyncio.Lock()
        # Started when the first session becomes renewable; manager construction may be synchronous.
        self._session_activity_renewer: asyncio.Task[None] | None = None
        # Set whenever a session becomes renewable, so one that attaches while the renewer is waiting
        # out its interval is stamped on the next loop turn rather than up to an interval later.
        self._session_activity_wakeup: asyncio.Event | None = None
        self._session_activity_loop: asyncio.AbstractEventLoop | None = None
        self._session_activity_last_stamped_at: dict[str, float] = {}
        # Sessions driven by a caller that holds no cleanup lease — an SDK inline action reads a
        # session another runnable owns. Refcounted by session id: concurrent actions share one.
        self._driven_session_refcounts: dict[str, int] = {}
        # A failed release retains its lease for cleanup attribution but must stop renewing: the
        # stamp outlives this process and would hold a browser past every deadline that reclaims it.
        self._released_session_ids: set[str] = set()

    @staticmethod
    def _matching_session_lease(
        lease: _PersistentSessionLease | None,
        session_id: str,
        organization_id: str,
    ) -> _PersistentSessionLease | None:
        if lease is None or lease.session_id != session_id or lease.organization_id != organization_id:
            return None
        return lease

    async def _release_persistent_session(
        self,
        session_id: str,
        organization_id: str,
        lease: _PersistentSessionLease | None,
        run_id: str,
    ) -> bool:
        """True once nothing of this run's lease is left: released, or never held because its begin_session lost."""
        owner = self._matching_session_lease(lease, session_id, organization_id)
        context = skyvern_context.current()
        # A run whose begin_session lost never recorded an owner; releasing without one would free the holder's lease.
        expected_runnable_id: str | None = (context.browser_session_runnable_id if context else None) or run_id
        expected_runnable_generation_id: str | None = None
        expected_browser_state: BrowserState | None = owner.browser_state if owner else None

        if owner is not None:
            self._released_session_ids.add(session_id)
            expected_runnable_id = owner.runnable_id
            expected_runnable_generation_id = owner.runnable_generation_id
        elif context and context.browser_session_runnable_generation_id is not None:
            expected_runnable_generation_id = context.browser_session_runnable_generation_id

        released = await app.PERSISTENT_SESSIONS_MANAGER.release_browser_session(
            session_id=session_id,
            organization_id=organization_id,
            expected_runnable_id=expected_runnable_id,
            expected_runnable_generation_id=expected_runnable_generation_id,
            expected_browser_state=expected_browser_state,
        )
        return released or (owner is None and expected_runnable_generation_id is None)

    def _held_session_id_for_lookup(self, run_key: str, state: BrowserState) -> str | None:
        lease = self._persistent_session_leases.get(run_key)
        session_id = lease.session_id if lease is not None and lease.browser_state is state else None
        if session_id is None:
            # A close deferred for attached streams holds the run's lease while its browser stays published.
            params = pending_deferred_close_params(run_key)
            if params is not None and params.expected_browser_state is state:
                session_id = params.browser_session_id
        if session_id is None:
            return None
        note_lookup = getattr(app.PERSISTENT_SESSIONS_MANAGER, "note_workflow_browser_lookup", None)
        # False when the session manager holds the wrapper back, as while work bound to it still runs down.
        return session_id if callable(note_lookup) and note_lookup(session_id, run_key, state) is False else None

    def _keep_lease_until_deferred_release(
        self,
        workflow_run_id: str,
        lease: _PersistentSessionLease | None,
        stream_tombstone: _ClosingStreamState | None,
        superseded: Callable[[], bool],
    ) -> None:
        """A release the session manager deferred keeps the run's lease and stream tombstone until it has ended."""
        pending = getattr(app.PERSISTENT_SESSIONS_MANAGER, "pending_owner_release", None)
        if lease is None or not callable(pending):
            return
        release: asyncio.Future[bool] | None = pending(
            lease.session_id,
            lease.organization_id,
            expected_runnable_id=lease.runnable_id,
            expected_runnable_generation_id=lease.runnable_generation_id,
            expected_browser_state=lease.browser_state,
        )
        if release is None:
            return
        session_id = lease.session_id

        def settled(finished: asyncio.Future[bool]) -> None:
            if finished.cancelled() or finished.exception() is not None or finished.result() is not True:
                LOG.warning(
                    "Deferred persistent-session release did not complete; leaving the row to the reaper",
                    workflow_run_id=workflow_run_id,
                    browser_session_id=session_id,
                )
            self._discard_session_lease(workflow_run_id, lease)
            if not superseded():
                complete_stream_teardown(workflow_run_id)
            elif stream_tombstone is not None:
                complete_owned_stream_teardown(workflow_run_id, stream_tombstone)

        release.add_done_callback(settled)

    def _discard_session_lease(self, run_id: str, lease: _PersistentSessionLease | None) -> None:
        if lease is not None and self._persistent_session_leases.get(run_id) is lease:
            self._persistent_session_leases.pop(run_id, None)
            self._released_session_ids.discard(lease.session_id)
        lease_owner = self._session_lease_owners.get(run_id)
        if lease_owner is not None and lease_owner[0] is lease:
            del self._session_lease_owners[run_id]

    @asynccontextmanager
    async def acquiring_session_runnable(self, runnable_id: str | None) -> AsyncIterator[None]:
        acquiring_runnables = getattr(self, "_acquiring_session_runnables", None)
        if acquiring_runnables is None:
            acquiring_runnables = self._acquiring_session_runnables = {}
        if runnable_id is not None:
            acquiring_runnables[runnable_id] = acquiring_runnables.get(runnable_id, 0) + 1
        try:
            yield
        finally:
            if runnable_id is not None:
                remaining = acquiring_runnables.get(runnable_id, 0) - 1
                if remaining > 0:
                    acquiring_runnables[runnable_id] = remaining
                else:
                    acquiring_runnables.pop(runnable_id, None)

    def _store_session_lease(self, run_id: str, lease: _PersistentSessionLease) -> None:
        owner = run_owner(run_id)
        # A superseded execution resuming from acquisition keeps its successor's lease; its publication is rejected.
        if is_superseded_owner(run_id, owner) or is_displaced_owner(owner):
            return
        self._persistent_session_leases[run_id] = lease
        self._session_lease_owners[run_id] = (lease, owner)
        self._released_session_ids.discard(lease.session_id)
        self._start_session_activity_renewal()

    async def begin_session_activity_renewal(self, session_id: str | None) -> None:
        """Renew a session's liveness for a caller that drives it without holding a cleanup lease.

        An SDK inline action reads a session owned by another runnable, so it can create no lease and
        nothing else stamps ``last_activity_at`` while it runs. The awaited initial stamp closes the
        attach-time gap; the caller's lifetime bounds subsequent renewals.
        """
        if session_id is None:
            return
        self._prepare_session_activity_loop()
        self._driven_session_refcounts[session_id] = self._driven_session_refcounts.get(session_id, 0) + 1
        try:
            await app.DATABASE.browser_sessions.touch_last_activity(session_id)
            self._session_activity_last_stamped_at[session_id] = asyncio.get_running_loop().time()
        finally:
            self._start_session_activity_renewal()

    def end_session_activity_renewal(self, session_id: str | None) -> None:
        if session_id is None:
            return
        remaining = self._driven_session_refcounts.get(session_id, 0) - 1
        if remaining > 0:
            self._driven_session_refcounts[session_id] = remaining
        else:
            self._driven_session_refcounts.pop(session_id, None)
        if self._session_activity_wakeup is not None:
            self._session_activity_wakeup.set()

    def _prepare_session_activity_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._session_activity_loop is not loop:
            self._session_activity_last_stamped_at.clear()
            self._session_activity_loop = loop
        return loop

    def _start_session_activity_renewal(self) -> None:
        loop = self._prepare_session_activity_loop()
        if self._session_activity_renewer is None or self._session_activity_renewer.done():
            self._session_activity_wakeup = asyncio.Event()
            self._session_activity_renewer = loop.create_task(
                self._renew_session_activity_leases(), name="persistent_session_activity_renewal"
            )
        if self._session_activity_wakeup is not None:
            self._session_activity_wakeup.set()

    def _renewable_session_ids(self) -> set[str]:
        held = {lease.session_id for lease in self._persistent_session_leases.values()} - self._released_session_ids
        # Driven sessions are not subtracted by a failed release: their renewal ends with the request
        # that registered them, so unlike a retained lease they cannot stamp a browser nobody is using.
        driven = {session_id for session_id, count in self._driven_session_refcounts.items() if count > 0}
        return held | driven

    async def _renew_session_activity_leases(self) -> None:
        # The session Pod ends a session on last_activity_at alone; proxy-only writes left off-proxy
        # runs with no liveness stamp (SKY-15568).
        # Stamps before waiting: waiting first left work shorter than the interval never writing at all,
        # and an attach can land on a session already at the end of its base budget (SKY-16256).
        # Exits once nothing is renewable; the next attach starts a fresh task.
        wakeup = self._session_activity_wakeup
        if wakeup is None:
            return
        while True:
            # Clear before taking the snapshot so attaches during a renewal round still wake the next one.
            wakeup.clear()
            session_ids = self._renewable_session_ids()
            if not session_ids:
                return
            now = asyncio.get_running_loop().time()
            for session_id in session_ids:
                # The per-session throttle is intentionally shared by leases and SDK-driven actions.
                last_stamped_at = self._session_activity_last_stamped_at.get(session_id)
                if last_stamped_at is not None and now - last_stamped_at < SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS:
                    continue
                try:
                    await app.DATABASE.browser_sessions.touch_last_activity(session_id)
                except Exception:
                    LOG.warning(
                        "Failed to renew browser session activity lease",
                        browser_session_id=session_id,
                        exc_info=True,
                    )
                self._session_activity_last_stamped_at[session_id] = asyncio.get_running_loop().time()

            session_ids = self._renewable_session_ids()
            for stale_id in self._session_activity_last_stamped_at.keys() - session_ids:
                self._session_activity_last_stamped_at.pop(stale_id, None)
            if not session_ids:
                return
            now = asyncio.get_running_loop().time()
            next_due = min(
                self._session_activity_last_stamped_at.get(session_id, now)
                + SESSION_ACTIVITY_RENEWAL_INTERVAL_SECONDS
                - now
                for session_id in session_ids
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(wakeup.wait(), timeout=max(0.0, next_due))

    def live_session_runnable_ids(self) -> set[str]:
        lease_runnable_ids = {lease.runnable_id for lease in self._persistent_session_leases.values()}
        acquiring_runnable_ids = {
            runnable_id for runnable_id, count in self._acquiring_session_runnables.items() if count > 0
        }
        return set(self._persistent_session_leases) | lease_runnable_ids | acquiring_runnable_ids

    async def _start_frame_publisher(
        self,
        *,
        browser_state: BrowserState,
        workflow_run_id: str | None = None,
        task_id: str | None = None,
        organization_id: str | None = None,
    ) -> None:
        """Best-effort start a CDP frame publisher for this entity.

        Gated on ``browser_state.browser_artifacts.needs_cdp_frame_publisher``,
        which remote-CDP creators stamp. Local Playwright contexts leave it
        False and skip publishing. Never raises.
        """
        # Strict equality; MagicMock attributes are truthy by default.
        if browser_state.browser_artifacts.needs_cdp_frame_publisher is not True:
            return
        stream_key = _resolve_stream_key(workflow_run_id=workflow_run_id, task_id=task_id)
        if not stream_key or not organization_id:
            return
        obsolete: CDPFramePublisher | None = None
        run_key = workflow_run_id or task_id or ""
        async with self._publisher_lock:
            existing = self._frame_publishers.get(stream_key)
            current_page = self.pages.get(run_key)
            was_current = current_page is browser_state
            # A run already mapped to another browser is not this caller's to publish, even before any publisher
            # exists. Only the run's current browser may replace a publisher left for a different browser; a repeated
            # or untracked start leaves the running publisher alone.
            if current_page is not None and not was_current:
                return
            if existing is not None and (not was_current or existing.browser_state is browser_state):
                return
            try:
                publisher = CDPFramePublisher(
                    browser_state=browser_state,
                    stream_key=stream_key,
                    organization_id=organization_id,
                )
                await publisher.start()
                if was_current and self.pages.get(run_key) is not browser_state:
                    # The run moved to another browser during start, so this publisher lost and is never registered.
                    obsolete = publisher
                else:
                    if self._frame_publishers.get(stream_key) is existing:
                        obsolete = existing
                    self._frame_publishers[stream_key] = publisher
            except Exception:
                LOG.warning(
                    "Failed to start CDP frame publisher; livestream may be unavailable",
                    stream_key=stream_key,
                    organization_id=organization_id,
                    exc_info=True,
                )
                return
            # Tie publisher lifetime to BrowserState.close() so any close path
            # stops it without needing to know about the publisher registry.
            captured_stream_key = stream_key

            async def _on_browser_state_close() -> None:
                # Pop under the same lock that guards ``_start_frame_publisher``
                # so a concurrent restart cannot slip past the registry check
                # and orphan a second publisher. ``pub.stop()`` runs outside
                # the lock — it awaits the task's exit and must not block
                # other publishers from starting.
                async with self._publisher_lock:
                    if self._frame_publishers.get(captured_stream_key) is not publisher:
                        return
                    pub = self._frame_publishers.pop(captured_stream_key)
                try:
                    await pub.stop()
                except Exception:
                    LOG.debug(
                        "CDP frame publisher stop raised during browser-state close; ignored",
                        stream_key=captured_stream_key,
                        exc_info=True,
                    )

            if obsolete is not publisher:
                browser_state.add_on_close(_on_browser_state_close)
        if obsolete is not None:
            try:
                await obsolete.stop()
            except Exception:
                LOG.debug("Obsolete CDP frame publisher stop raised; ignored", stream_key=stream_key, exc_info=True)

    async def _stop_frame_publisher(
        self,
        *,
        workflow_run_id: str | None = None,
        task_id: str | None = None,
        browser_state: BrowserState | None = None,
    ) -> None:
        """Best-effort: stop the publisher matching this entity, and only one for ``browser_state`` when given."""
        stream_key = _resolve_stream_key(workflow_run_id=workflow_run_id, task_id=task_id)
        if not stream_key:
            return
        publisher = self._frame_publishers.get(stream_key)
        if publisher is None or (browser_state is not None and publisher.browser_state is not browser_state):
            return
        del self._frame_publishers[stream_key]
        try:
            await publisher.stop()
        except Exception:
            LOG.debug(
                "CDP frame publisher stop raised; ignored",
                stream_key=stream_key,
                exc_info=True,
            )

    async def get_or_resolve_engine_selection(
        self,
        *,
        run_key: str | None,
        context: BrowserEngineContext,
    ) -> BrowserEngineSelection:
        """Single owner of a logical run's engine selection: resolve it once under ``run_key`` and
        reuse it for EVERY browser resource in the run — this manager's states and the persistent
        session attach alike — so all paths for one run share one pinned engine and recreation never
        re-resolves to a different one (e.g. after a flag flip). Resolution per key is single-flighted
        via a per-key owner task, so concurrent first acquisitions await one resolution and receive
        the same frozen selection while different keys resolve concurrently. ``run_key`` None means an
        ephemeral resource with no durable run identity: it is not pinned or cached (the resolver still
        fails closed on capability). The source-capability check runs on every return, including cache
        hits, so a capability-restricted run fails closed the moment it reaches an unsupported source.

        Failure-bounded: if the shared resolution finishes exceptionally (resolver raised, or terminal
        cleanup cancelled it) the owner is dropped so nothing is stored and a later acquisition
        re-resolves cleanly — no orphan owner accumulates on failed run keys."""
        if run_key is None:
            return await resolve_browser_engine(context)
        # Resolve the flag under the SAME key the owner is pinned by, so a run selects one engine no
        # matter which resource creates the browser first — a caller may pin under workflow_run_id while
        # deliberately leaving it out of the context (task-first creation keeps its download-dir scoping).
        if context.run_key != run_key:
            context = replace(context, run_key=run_key)
        while True:
            owner = self._engine_owners.get(run_key)
            if owner is None:
                # No await between the miss and the store, so concurrent first acquisitions for one key
                # observe the same owner and share its single resolution task (single-flight).
                owner = _EngineSelectionOwner(asyncio.ensure_future(resolve_browser_engine(context)))
                self._engine_owners[run_key] = owner
                # Reap the owner if its resolution ends with nothing selectable (failed/cancelled, or
                # marked dropping) and no live waiter, so it neither lingers nor leaks an exception.
                owner.task.add_done_callback(functools.partial(self._reap_failed_owner, run_key, owner))
                break
            if not owner.terminal:
                break
            # Terminal owner mid-teardown: wait it out, evict once it ends, then loop for a fresh owner.
            try:
                await asyncio.shield(owner.task)
            except asyncio.CancelledError:
                if (t := asyncio.current_task()) is not None and t.cancelling() > 0:
                    raise  # this acquirer itself was cancelled — leave the still-running owner untouched
            except Exception:
                pass
            if owner.task.done() and self._engine_owners.get(run_key) is owner:
                del self._engine_owners[run_key]
        # shield so cancelling THIS waiter cannot cancel the shared resolution task (asyncio otherwise
        # propagates it); only terminal cleanup cancels the task. Evicting a failed/cancelled/terminal owner
        # is the done-callback's job, so a waiter cancel never drops a healthy owner here (even after success).
        selection = await asyncio.shield(owner.task)
        selection.ensure_supports(context.browser_source)
        return selection

    def _reap_failed_owner(self, run_key: str, owner: _EngineSelectionOwner, task: asyncio.Task) -> None:
        """Done-callback for an owner's resolution task. Consumes the outcome so a failed/cancelled
        resolution never surfaces an unretrieved-exception warning, and evicts the owner when it should
        no longer be selectable — finished exceptionally/cancelled OR marked terminal by cleanup —
        provided it is still the current owner for ``run_key`` (``is owner`` guards a reused key). A
        successful, non-terminal selection is kept."""
        failed = task.cancelled() or task.exception() is not None
        if (failed or owner.terminal) and self._engine_owners.get(run_key) is owner:
            del self._engine_owners[run_key]

    async def _drop_engine_owner(self, run_key: str | None) -> None:
        """Terminally remove a run's pinned engine owner. Idempotent. Marks the owner terminal, cancels
        the in-flight resolution, and AWAITS its termination (keeping the owner registered as it unwinds)
        so no second same-key resolver starts until the first definitively ends — even one that
        suppresses/delays cancellation. If THIS cleanup coroutine is itself cancelled while the resolver
        still runs, the cancellation propagates and the terminal owner stays registered. Removes by id."""
        if run_key is None:
            return
        owner = self._engine_owners.get(run_key)
        if owner is None:
            return
        owner.terminal = True
        if not owner.task.done():
            owner.task.cancel()
        try:
            # shield keeps the resolver alive if this cleanup coroutine is cancelled mid-await. Propagate
            # only OUR cancellation (via the current task's cancellation count) — never the resolver
            # task's own cancellation surfacing through shield — so an external cancel is never swallowed
            # (even if the resolver finishes in the same tick); the owner stays for its done-callback.
            await asyncio.shield(owner.task)
        except asyncio.CancelledError:
            if (t := asyncio.current_task()) is not None and t.cancelling() > 0:
                raise
        except Exception:
            pass
        if self._engine_owners.get(run_key) is owner:
            del self._engine_owners[run_key]

    def _repin_engine_selection(self, run_key: str | None, selection: BrowserEngineSelection) -> None:
        """Replace a run's pinned engine owner with an already-resolved ``selection`` so later
        browser-resource creation reuses it. Guarded no-op for an ephemeral (``run_key`` None),
        already-removed, or ``terminal`` owner — never resurrects a missing/terminal owner."""
        if run_key is None:
            return
        owner = self._engine_owners.get(run_key)
        if owner is None or owner.terminal:
            return
        resolved: asyncio.Future[BrowserEngineSelection] = asyncio.get_running_loop().create_future()
        resolved.set_result(selection)
        owner.task = resolved

    async def _create_browser_state(
        self,
        proxy_location: ProxyLocationInput = None,
        url: str | None = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_permanent_id: str | None = None,
        script_id: str | None = None,
        organization_id: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        cdp_port: int | None = None,
        browser_profile_id: str | None = None,
        browser_session_id: str | None = None,
        engine_run_key: str | None = None,
        engine_workflow_run_id: str | None = None,
        user_browser_type: str | None = None,
        runtime_event_context: BrowserRuntimeLogContext | None = None,
        profile_read_only: bool = False,
        timezone_id: str | None = None,
        profile_export_fork: bool = False,
    ) -> BrowserState:
        requested_at_monotonic = time.monotonic()
        if browser_session_id:
            await app.AGENT_FUNCTION.refuse_replacement_browser(browser_session_id)
        # Every new browser passes here, so a run targeted at a machine can never get a hosted one.
        machine_attach = await machine_browser_for_run(
            organization_id,
            engine_workflow_run_id or workflow_run_id,
            task_id,
            browser_address=browser_address,
            browser_session_id=browser_session_id,
        )
        if machine_attach is not None:
            # The machine's browser keeps its own network, profile and clock.
            LOG.info(
                "Run settings left out for a machine's browser",
                workflow_run_id=workflow_run_id,
                proxy_location=str(proxy_location) if proxy_location else None,
                browser_profile_id=browser_profile_id,
                timezone_id=timezone_id,
            )
            browser_address, cdp_connect_headers = machine_attach.browser_address, machine_attach.cdp_connect_headers
            proxy_location, browser_profile_id, timezone_id, user_browser_type = None, None, None, None
        acquisition_context = runtime_event_context or BrowserRuntimeLogContext.for_run(
            workflow_run_id=engine_workflow_run_id or workflow_run_id,
            task_id=task_id,
            browser_session_id=browser_session_id,
            organization_id=organization_id,
        )
        # Truthiness, not `is not None`: the creators treat an empty address as absent and launch a browser.
        acquire_mode: AcquireMode = "attach" if browser_address else "create"
        # Own the first-try sample OUTSIDE the failure-emit context so it is still open when the
        # canonical acquire_result event is emitted, and so it spans the engine boot-fallback retry
        # below — a boot fallback must count as one acquisition that was not a first-try success.
        with (
            browser_acquisition_scope(acquire_mode),
            log_browser_acquisition_failure(
                LOG, lambda: with_acquired_browser_runtime(acquisition_context), acquire_mode
            ),
        ):
            # Fail closed before any driver/browser launch: a recognized engine selection can only be
            # honored where the cloud dynamic-browser creator is registered (cloud dynamic lane, or a
            # cloud fixed-worker whose compliance wrapper reroutes there). On OSS/self-host that creator
            # is absent, so the base factory would launch settings.BROWSER_TYPE and silently ignore the
            # selection — refuse instead. Null/unrecognized selections keep the existing legacy behavior.
            if (
                to_persistent_session_browser_type(user_browser_type) is not None
                and not runtime_supports_browser_type_selection()
            ):
                raise SelectedBrowserTypeUnsupportedError(str(user_browser_type))

            run_key = engine_run_key or canonical_run_key(
                workflow_run_id=workflow_run_id, task_id=task_id, script_id=script_id
            )
            engine_selection = await self.get_or_resolve_engine_selection(
                run_key=run_key,
                context=BrowserEngineContext(
                    organization_id=organization_id,
                    # Engine-flag identity only: a caller that pins under workflow_run_id while keeping it out
                    # of browser-context creation (task-first, for download-dir scoping) passes it via
                    # engine_workflow_run_id, so the flag's distinct_id AND its workflow_run_id property both
                    # match the pinned run. The browser context below still uses the raw workflow_run_id.
                    workflow_run_id=engine_workflow_run_id or workflow_run_id,
                    workflow_permanent_id=workflow_permanent_id,
                    task_id=task_id,
                    script_id=script_id,
                    browser_source=settings.BROWSER_TYPE,
                ),
            )
            context = skyvern_context.current()

            async def _start(selection: BrowserEngineSelection) -> BrowserState:
                nonlocal acquisition_context
                acquisition_context = replace(acquisition_context, browser_engine=selection.name)
                LOG.info(
                    "Creating browser state",
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    browser_source=settings.BROWSER_TYPE,
                    **selection.attribution(),
                )
                try:
                    pw = await selection.start_driver()
                except Exception as start_error:
                    # Mark a fallback-eligible driver-start failure so the boundary can degrade once; a
                    # no-fallback selection (and CancelledError, a BaseException) propagates unchanged.
                    if selection.boot_fallback_selection is None:
                        raise
                    raise BrowserEngineBootstrapError(f"{selection.name} driver failed to start") from start_error
                try:
                    (
                        browser_context,
                        browser_artifacts,
                        browser_cleanup,
                    ) = await BrowserContextFactory.create_browser_context(
                        pw,
                        proxy_location=proxy_location,
                        url=url,
                        task_id=task_id,
                        workflow_run_id=workflow_run_id,
                        workflow_permanent_id=workflow_permanent_id,
                        script_id=script_id,
                        organization_id=organization_id,
                        extra_http_headers=extra_http_headers,
                        cdp_connect_headers=cdp_connect_headers,
                        browser_address=browser_address,
                        cdp_port=cdp_port,
                        browser_address_is_server_assigned=bool(context and context.browser_address_is_server_assigned),
                        browser_profile_id=browser_profile_id,
                        profile_read_only=profile_read_only,
                        browser_session_id=browser_session_id,
                        user_browser_type=user_browser_type,
                        engine_selection=selection,
                        _reconcile_persistent_init_scripts=browser_session_id is not None,
                        **(MachineBrowserAttach.ATTACH_ONLY_KWARGS if machine_attach else {}),
                        **({"timezone_id": timezone_id} if timezone_id is not None else {}),
                        **({"_profile_export_fork": True} if profile_export_fork else {}),
                    )
                except BaseException:
                    # start() launched the local Node driver; stop it (time-bounded) so a failed context
                    # creation doesn't leak it, and never let a stop() error/timeout mask the original.
                    try:
                        async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT):
                            await pw.stop()
                    except Exception:
                        LOG.warning(
                            "Failed to stop Playwright driver after browser-context creation failure",
                            task_id=task_id,
                            workflow_run_id=workflow_run_id,
                            exc_info=True,
                        )
                    raise
                acquisition_context = with_acquired_browser_runtime(acquisition_context)
                state = RealBrowserState(
                    pw=pw,
                    browser_context=browser_context,
                    page=None,
                    browser_artifacts=browser_artifacts,
                    browser_cleanup=browser_cleanup,
                    release_driver_on_close=bool(browser_address),
                    engine_selection=selection,
                    browser_context_route_policy_url=url,
                    runtime_event_context=acquisition_context,
                )
                # The proxy this context was actually built with. A reader naming the hop that failed
                # cannot recover it from anywhere else once the context exists.
                state.built_with_proxy_location = proxy_location
                state.profile_read_only = profile_read_only
                state.timezone_id = timezone_id
                # The pre-dispatch address heuristic is passed as-is; the canonical event resolves it
                # to the mode a vendor branch recorded at dispatch time (a create that ignores a
                # fallback browser_address), covering both this success and the failure path uniformly.
                state.record_browser_acquisition(acquire_mode, requested_at_monotonic)
                return state

            # At most two attempts: a fallback-eligible (Rustwright) selection degrades EXACTLY ONCE to its
            # classical boot fallback before any usable context; the classical has none, so it then propagates.
            boot_fallback = engine_selection.boot_fallback_selection
            try:
                state = await _start(engine_selection)
            except BrowserEngineBootstrapError:
                if boot_fallback is None:
                    raise
                LOG.warning(
                    "Browser engine boot failed before a usable context; falling back once to its classical engine",
                    failed_engine=engine_selection.name,
                    fallback_engine=boot_fallback.name,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    exc_info=True,
                )
                # An application-level retry across engines: the eventual success is not a first-try one.
                note_fallback_target(FALLBACK_TARGET_CLASSICAL_ENGINE)
                if machine_attach is not None:
                    # The attach token is one-use and the failed boot may have spent it.
                    machine_attach = await machine_browser_for_run(
                        organization_id,
                        engine_workflow_run_id or workflow_run_id,
                        task_id,
                        browser_address=None,
                        browser_session_id=browser_session_id,
                    )
                    if machine_attach is None:
                        raise
                    browser_address = machine_attach.browser_address
                    cdp_connect_headers = machine_attach.cdp_connect_headers
                self._repin_engine_selection(run_key, boot_fallback)
                app.AGENT_FUNCTION.note_browser_relaunch(None, "engine_fallback")
                return await _start(boot_fallback)
            if boot_fallback is not None:
                # Commit-strip: re-pin the same engine with its boot fallback removed so a later same-run
                # recreation reuses the effective engine and can no longer fall back.
                self._repin_engine_selection(run_key, replace(engine_selection, boot_fallback_selection=None))
            return state

    def evict_page(self, page_id: str) -> None:
        browser_state = self.pages.pop(page_id, None)
        if browser_state is not None:
            self._forget_run_publication(page_id, browser_state)

    def _publish_run_browser(self, workflow_run_id: str, browser_state: BrowserState, *, exclusive: bool) -> bool:
        if self.is_local_browser_state_retired(browser_state):
            return False
        # A superseded execution never publishes over the registration that replaced it, even after that one exits.
        owner = run_owner(workflow_run_id)
        if is_superseded_owner(workflow_run_id, owner) or is_displaced_owner(owner):
            return False
        previous = self._run_publications.get(workflow_run_id)
        if (
            previous is not None
            and previous.exclusive
            and previous.browser_state is not browser_state
            and previous.owner is not None
            and not previous.owner.is_same(owner)
        ):
            self._displaced_run_publications.setdefault(workflow_run_id, []).append(previous)
        self.pages[workflow_run_id] = browser_state
        task_ids = previous.task_ids if previous is not None and previous.browser_state is browser_state else set()
        self._run_publications[workflow_run_id] = _RunPublication(browser_state, owner, exclusive, task_ids)
        return True

    def _alias_task(self, task_id: str, workflow_run_id: str | None, browser_state: BrowserState) -> None:
        if self.is_local_browser_state_retired(browser_state):
            return
        self.pages[task_id] = browser_state
        publication = self._run_publications.get(workflow_run_id) if workflow_run_id else None
        if publication is not None and publication.browser_state is browser_state:
            publication.task_ids.add(task_id)

    def _session_publication_guard(self, workflow_run_id: str | None) -> Callable[[], bool] | None:
        # The same fence _publish_run_browser applies, evaluated by the session cache at its own mutation.
        if not workflow_run_id:
            return None
        owner = run_owner(workflow_run_id)
        return lambda: not (is_superseded_owner(workflow_run_id, owner) or is_displaced_owner(owner))

    async def _reject_stale_session_browser(self, workflow_run_id: str, browser_state: BrowserState) -> NoReturn:
        # The session's remote browser, cookies and occupancy now serve the successor; only this local driver goes.
        # Nothing else owns this never-published wrapper, so its bounded detach finishes before a cancel propagates.
        detach = asyncio.ensure_future(browser_state.detach_remote_driver())
        cancelled = False
        while not detach.done():
            try:
                await asyncio.wait({detach})
            except asyncio.CancelledError:
                cancelled = True
        if not detach.cancelled() and (error := detach.exception()) is not None:
            LOG.warning(
                "Failed to detach a superseded session browser", workflow_run_id=workflow_run_id, exc_info=error
            )
        if cancelled:
            raise asyncio.CancelledError
        await self._reject_superseded_publication(workflow_run_id, browser_state, exclusive=False)

    async def _reject_superseded_publication(
        self, workflow_run_id: str, browser_state: BrowserState, *, exclusive: bool
    ) -> NoReturn:
        if exclusive and not self.is_local_browser_state_retired(browser_state):
            await self._close_unpublished(browser_state)
        owner = run_owner(workflow_run_id)
        attempt_number = owner.registration.attempt_number if owner is not None else None
        raise WorkflowAttemptDispatchSuperseded(workflow_run_id, attempt_number or 1)

    async def _close_unpublished(self, browser_state: BrowserState) -> None:
        # Nothing else owns an unpublished browser, so its close finishes before a cancel propagates.
        close = asyncio.ensure_future(
            browser_state.close(close_browser_on_completion=True, persist_session_state=False)
        )
        cancelled = False
        while not close.done():
            try:
                await asyncio.wait({close})
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        close.result()

    def _select_displaced_for_close(self, run_key: str, entries: Iterable[_RunPublication]) -> list[BrowserState]:
        # Drops only the displaced owner's own aliases; a browser another live run still uses is left to that run.
        selected: list[BrowserState] = []
        for entry in entries:
            state = entry.browser_state
            for task_id in entry.task_ids:
                if self.pages.get(task_id) is state:
                    del self.pages[task_id]
            if self._shared_with_another_workflow_run(run_key, state) or is_external_browser_state(state):
                continue
            self._retired_browser_states.add(state)
            selected.append(state)
        return selected

    async def _close_displaced(self, workflow_run_id: str, browser_states: Iterable[BrowserState]) -> None:
        for displaced_state in browser_states:
            try:
                await displaced_state.close(close_browser_on_completion=True, persist_session_state=False)
            except Exception:
                LOG.warning(
                    "Failed to close a displaced superseded browser", workflow_run_id=workflow_run_id, exc_info=True
                )

    def _forget_run_publication(self, run_id: str, browser_state: BrowserState) -> None:
        publication = self._run_publications.get(run_id)
        if publication is not None and publication.browser_state is browser_state:
            del self._run_publications[run_id]

    def inherit_deferred_session_lease(
        self,
        workflow_run_id: str,
        *,
        session_id: str,
        organization_id: str,
        runnable_id: str,
        runnable_generation_id: str | None,
        browser_state: BrowserState,
    ) -> None:
        # A lease the run already holds is newer than the deferral's and stays.
        if workflow_run_id in self._persistent_session_leases:
            return
        lease = _PersistentSessionLease(
            session_id=session_id,
            organization_id=organization_id,
            runnable_id=runnable_id,
            browser_state=browser_state,
            runnable_generation_id=runnable_generation_id,
        )
        self._store_session_lease(workflow_run_id, lease)
        if self._persistent_session_leases.get(workflow_run_id) is not lease:
            return
        # Owned by the registered execution that already adopted this browser, never by the finalizer's context; a
        # successor that has not looked it up yet takes the lease over on its adoption.
        publication = self._run_publications.get(workflow_run_id)
        adopter = (
            publication.owner
            if publication is not None
            and publication.browser_state is browser_state
            and is_registered_owner(workflow_run_id, publication.owner)
            else None
        )
        self._session_lease_owners[workflow_run_id] = (lease, adopter)

    def is_local_browser_state_retired(self, browser_state: BrowserState) -> bool:
        return browser_state in self._retired_browser_states

    def claim_local_driver_retirement(
        self,
        workflow_run_id: str,
        owner: RunOwner,
        browser_state: BrowserState,
        session_id: str,
        organization_id: str,
        runnable_id: str,
        generation: str,
    ) -> bool:
        publication = self._run_publications.get(workflow_run_id)
        lease = self._persistent_session_leases.get(workflow_run_id)
        lease_owner = self._session_lease_owners.get(workflow_run_id)
        if (
            self.is_local_browser_state_retired(browser_state)
            or lease is None
            or lease.browser_state is not browser_state
            or (lease.session_id, lease.organization_id, lease.runnable_id, lease.runnable_generation_id)
            != (session_id, organization_id, runnable_id, generation)
            or lease_owner is None
            or lease_owner[0] is not lease
            or not owner.is_same(lease_owner[1])
            or self._driven_session_refcounts.get(session_id, 0) != 0
            or self._acquiring_session_runnables.get(runnable_id, 0) != 0
            or not is_registered_owner(workflow_run_id, owner)
            or publication is None
            or not owner.is_same(publication.owner)
            or publication.browser_state is not browser_state
            or self.pages.get(workflow_run_id) is not browser_state
            or self._live_run_ids_sharing(browser_state) != {workflow_run_id}
            or any(key != workflow_run_id and state.pw is browser_state.pw for key, state in self.pages.items())
            or any(
                entry.browser_state.pw is browser_state.pw
                for entries in self._displaced_run_publications.values()
                for entry in entries
            )
        ):
            return False
        self._retired_browser_states.add(browser_state)
        return True

    def is_held_by_newer_adopter(self, workflow_run_id: str, owner: RunOwner, browser_state: BrowserState) -> bool:
        # A rebind revoking the adopter's authority leaves its disposal duty: its cleanup claims this record by identity.
        publication = self._run_publications.get(workflow_run_id)
        return (
            publication is not None
            and publication.browser_state is browser_state
            and is_newer_live_owner(workflow_run_id, owner, publication.owner)
        )

    def _adopt_run_resources(self, workflow_run_id: str, browser_state: BrowserState) -> None:
        if self.is_local_browser_state_retired(browser_state):
            return
        app.WORKFLOW_CONTEXT_MANAGER.note_browser_use(browser_state, workflow_run_id)
        # Runs before the adopter's first await, so a superseded execution's claim either precedes it or loses.
        # A superseded execution touching the cache must not take ownership back from its registered successor.
        owner = run_owner(workflow_run_id)
        if not is_registered_owner(workflow_run_id, owner):
            return
        publication = self._run_publications.get(workflow_run_id)
        if publication is not None and publication.browser_state is browser_state:
            publication.owner = owner
        lease_owner = self._session_lease_owners.get(workflow_run_id)
        if lease_owner is not None and lease_owner[0].browser_state is browser_state:
            self._session_lease_owners[workflow_run_id] = (lease_owner[0], owner)
        # A deferred close still holds this browser's session lease: the adopter takes it now, before its own cleanup
        # can re-arm that deferral without it.
        params = pending_deferred_close_params(workflow_run_id)
        if (
            params is not None
            and params.expected_browser_state is browser_state
            and params.browser_session_id is not None
            and params.organization_id is not None
            and params.expected_runnable_id is not None
        ):
            self.inherit_deferred_session_lease(
                workflow_run_id,
                session_id=params.browser_session_id,
                organization_id=params.organization_id,
                runnable_id=params.expected_runnable_id,
                runnable_generation_id=params.expected_runnable_generation_id,
                browser_state=browser_state,
            )

    def claim_superseded_run_resources(self, workflow_run_id: str, owner: RunOwner) -> SupersededRunClaim:
        lease_owner = self._session_lease_owners.get(workflow_run_id)
        if lease_owner is not None and owner.is_same(lease_owner[1]):
            self._discard_session_lease(workflow_run_id, lease_owner[0])
            drop_run_recording(lease_owner[0].browser_state, workflow_run_id)
        # A successor registered in this process keeps using the run's pinned engine.
        engine_owner = self._engine_owners.get(workflow_run_id) if is_registered_owner(workflow_run_id, owner) else None
        displaced = self._displaced_run_publications.get(workflow_run_id, [])
        remaining = [entry for entry in displaced if not owner.is_same(entry.owner)]
        if remaining:
            self._displaced_run_publications[workflow_run_id] = remaining
        else:
            self._displaced_run_publications.pop(workflow_run_id, None)
        displaced_states = self._select_displaced_for_close(
            workflow_run_id, [entry for entry in displaced if owner.is_same(entry.owner)]
        )
        publication = self._run_publications.get(workflow_run_id)
        if publication is None or not owner.is_same(publication.owner):
            return SupersededRunClaim(
                owner=owner, engine_owner=engine_owner, displaced_browser_states=tuple(displaced_states)
            )
        del self._run_publications[workflow_run_id]
        browser_state = publication.browser_state
        drop_run_recording(browser_state, workflow_run_id)
        if self.pages.get(workflow_run_id) is not browser_state:
            return SupersededRunClaim(
                owner=owner, engine_owner=engine_owner, displaced_browser_states=tuple(displaced_states)
            )
        shared = self._shared_with_another_workflow_run(workflow_run_id, browser_state)
        # Drop this run's own entries; another live run's entries for a shared browser stay.
        own_keys = (
            [
                workflow_run_id,
                *(task_id for task_id in publication.task_ids if self.pages.get(task_id) is browser_state),
            ]
            if shared
            else [
                page_id
                for page_id, state in self.pages.items()
                if state is browser_state
                and (page_id == workflow_run_id or not page_id.startswith(_WORKFLOW_RUN_KEY_PREFIX))
            ]
        )
        for page_id in own_keys:
            del self.pages[page_id]
        close = publication.exclusive and not shared and not is_external_browser_state(browser_state)
        if close:
            self._retired_browser_states.add(browser_state)
        return SupersededRunClaim(
            owner=owner,
            browser_state=browser_state,
            close=close,
            engine_owner=engine_owner,
            displaced_browser_states=tuple(displaced_states),
        )

    async def release_superseded_run_resources(self, workflow_run_id: str, claim: SupersededRunClaim) -> bool:
        # A successor registered in this process after the claim keeps using the run's pinned engine.
        if (
            claim.engine_owner is not None
            and self._engine_owners.get(workflow_run_id) is claim.engine_owner
            and not is_superseded_owner(workflow_run_id, claim.owner)
        ):
            await self._drop_engine_owner(workflow_run_id)
        await self._close_displaced(workflow_run_id, claim.displaced_browser_states)
        browser_state = claim.browser_state
        # The displaced closes skip on-close callbacks, so their publisher is retired here like the claimed state's.
        retiring = [*claim.displaced_browser_states, *([browser_state] if browser_state is not None else [])]
        stream_key = _resolve_stream_key(workflow_run_id=workflow_run_id, task_id=None)
        async with self._publisher_lock:
            publisher = self._frame_publishers.get(stream_key) if stream_key else None
            # The claim removed this execution's record, so a record for the same state is a successor's adoption.
            successor = self._run_publications.get(workflow_run_id)
            if (
                publisher is not None
                and stream_key is not None
                and any(publisher.browser_state is state for state in retiring)
                and not (successor is not None and successor.browser_state is publisher.browser_state)
            ):
                del self._frame_publishers[stream_key]
            else:
                publisher = None
        if publisher is not None:
            try:
                await publisher.stop()
            except Exception:
                LOG.debug("CDP frame publisher stop raised; ignored", stream_key=stream_key, exc_info=True)
        if browser_state is None or not claim.close:
            return False
        await browser_state.close(close_browser_on_completion=True, persist_session_state=False)
        return True

    def get_for_task(
        self, task_id: str, workflow_run_id: str | None = None, *, raise_on_hold: bool = False
    ) -> BrowserState | None:
        task_state = self.pages.get(task_id)
        run_state = self.pages.get(workflow_run_id) if workflow_run_id else None
        state = task_state if task_state is not None else run_state
        if state is None:
            return None
        if workflow_run_id:
            if (held_session_id := self._held_session_id_for_lookup(workflow_run_id, state)) is not None:
                if raise_on_hold:
                    raise BrowserSessionOwnershipConflict(held_session_id)
                return None
        if self.is_local_browser_state_retired(state):
            return None
        if task_state is None:
            LOG.info(
                "Browser state for task not found. Using browser state for workflow run",
                sampling=True,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
            self._alias_task(task_id, workflow_run_id, state)
        if workflow_run_id:
            self._adopt_run_resources(workflow_run_id, state)
        return state

    async def get_or_create_for_task(
        self,
        task: Task,
        browser_session_id: str | None = None,
        *,
        before_navigation: Callable[[BrowserState], None] | None = None,
        on_failed_start: Callable[[FailedToNavigateToUrl], None] | None = None,
    ) -> BrowserState:
        with _credential_use_refusal():
            if task.workflow_run_id:
                await app.AGENT_FUNCTION.enforce_workflow_run_credential_use(
                    None,
                    task.workflow_run_id,
                    organization_id=task.organization_id,
                    browser_session_id=browser_session_id,
                )
            elif task.requested_by and (browser_session_id or task.totp_identifier):
                await app.AGENT_FUNCTION.enforce_task_credential_use(task, browser_session_id)

        browser_state = self.get_for_task(
            task_id=task.task_id, workflow_run_id=task.workflow_run_id, raise_on_hold=True
        )
        lost_external_browser = False
        if browser_state is not None:
            if browser_session_id and not browser_state.is_connected():
                raise_if_browser_connection_lost(
                    browser_state, workflow_run_id=task.workflow_run_id, task_id=task.task_id
                )
                lost_external_browser = is_external_browser_state(browser_state)
                LOG.warning(
                    "Cached persistent-session browser state for task is disconnected; reconnecting",
                    task_id=task.task_id,
                    workflow_run_id=task.workflow_run_id,
                    browser_session_id=browser_session_id,
                )
                for stale_key in (task.task_id, task.workflow_run_id):
                    if stale_key and self.pages.get(stale_key) is browser_state:
                        self.pages.pop(stale_key, None)
                        self._forget_run_publication(stale_key, browser_state)
                browser_state = None
            else:
                return await _on_browser_state_acquired(
                    browser_state,
                    task.workflow_run_id,
                    live_run_ids=self._live_run_ids_sharing(browser_state),
                    task_id=task.task_id,
                    organization_id=task.organization_id,
                    browser_session_id=browser_session_id,
                    manager=self,
                )

        if browser_session_id:
            if not task.organization_id:
                raise MissingOrganizationForBrowserSession(browser_session_id)
            context = skyvern_context.current()
            expected_runnable_id = (
                task.task_id
                if task.workflow_run_id is None
                else (context.browser_session_runnable_id if context else None) or task.workflow_run_id
            )
            async with self.acquiring_session_runnable(expected_runnable_id):
                expected_runnable_generation_id: str | None
                if task.workflow_run_id is None:
                    # A later step re-begins under the lease it already holds, so cleanup's release still matches.
                    held = self._matching_session_lease(
                        self._persistent_session_leases.get(task.task_id), browser_session_id, task.organization_id
                    )
                    expected_runnable_generation_id = await app.PERSISTENT_SESSIONS_MANAGER.begin_session(
                        browser_session_id=browser_session_id,
                        runnable_type=PBS_TASK_RUNNABLE_TYPE,
                        runnable_id=task.task_id,
                        organization_id=task.organization_id,
                        expected_runnable_generation_id=held.runnable_generation_id if held else None,
                    )
                    if context is not None:
                        context.browser_session_runnable_id = expected_runnable_id
                        context.browser_session_runnable_generation_id = expected_runnable_generation_id
                else:
                    # The workflow service already acquired this lease. A task inside that workflow
                    # inherits the immutable workflow identity and never creates a competing task lease.
                    expected_runnable_generation_id = (
                        context.browser_session_runnable_generation_id if context else None
                    )
                download_run_id = (
                    resolve_run_download_id(skyvern_context.current(), fallback_run_id=expected_runnable_id)
                    or expected_runnable_id
                )
                LOG.info(
                    "Getting browser state for task from persistent sessions manager",
                    browser_session_id=browser_session_id,
                )
                generation_kwargs: _BrowserStateGenerationKwargs = {}
                if expected_runnable_generation_id is not None:
                    generation_kwargs["expected_runnable_generation_id"] = expected_runnable_generation_id
                # The task path intentionally omits workflow_run_id from PBS download scoping.
                # Preserve its authoritative Run identity for logs without changing those arguments.
                with browser_runtime_log_context(
                    BrowserRuntimeLogContext.for_run(
                        workflow_run_id=task.workflow_run_id,
                        task_id=task.task_id,
                        browser_session_id=browser_session_id,
                        organization_id=task.organization_id,
                    )
                ):
                    browser_state = await app.PERSISTENT_SESSIONS_MANAGER.get_browser_state(
                        browser_session_id,
                        organization_id=task.organization_id,
                        acquire=True,
                        expected_runnable_id=expected_runnable_id,
                        download_run_id=download_run_id,
                        task_id=task.task_id,
                        workflow_run_id=None,
                        url=task.url,
                        workflow_permanent_id=task.workflow_permanent_id,
                        **generation_kwargs,
                    )
                if browser_state is None:
                    LOG.warning(
                        "Browser state not found in persistent sessions manager",
                        browser_session_id=browser_session_id,
                    )
                else:
                    if task.organization_id:
                        LOG.info("User to occupy browser session here", browser_session_id=browser_session_id)
                    else:
                        LOG.warning("Organization ID is not set for task", task_id=task.task_id)
                    _retain_run_dialog_answers(
                        browser_state, task.workflow_run_id, live_run_ids=self._live_run_ids_sharing(browser_state)
                    )
                    await _rebind_pbs_download_dir(browser_state, download_run_id, browser_session_id)
                    self._store_session_lease(
                        expected_runnable_id,
                        _PersistentSessionLease(
                            session_id=browser_session_id,
                            organization_id=task.organization_id,
                            runnable_id=expected_runnable_id,
                            runnable_generation_id=expected_runnable_generation_id,
                            browser_state=browser_state,
                        ),
                    )
            if browser_state is not None:
                # Before the first goto, which can raise: the clean-up finds the browser by this entry.
                self._alias_task(task.task_id, task.workflow_run_id, browser_state)
                page = await browser_state.get_working_page()
                if page:
                    await _bind_browser_run(
                        browser_state,
                        task.workflow_run_id,
                        task_id=task.task_id,
                        organization_id=task.organization_id,
                        browser_session_id=browser_session_id,
                    )
                    if task.url and before_navigation is not None:
                        before_navigation(browser_state)
                    await _navigate_start(browser_state, page, task.url, on_failed_start)
                else:
                    LOG.warning("Browser state has no page", workflow_run_id=task.workflow_run_id)

        proxy_location = task.proxy_location
        extra_http_headers = task.extra_http_headers
        created_exclusive_browser = False
        if browser_state is None:
            created_exclusive_browser = not browser_session_id and not task.browser_address
            LOG.info("Creating browser state for task", task_id=task.task_id)
            session_timezone_id: str | None = None
            if browser_session_id and task.organization_id:
                session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, task.organization_id)
                # A registered external browser is only ever attached; there is no local one to launch in its place.
                if lost_external_browser or is_external_cdp_session(session):
                    raise lost_external_browser_error(session)
                if session:
                    if session.proxy_location is not None:
                        proxy_location = session.proxy_location
                    extra_http_headers = _merge_proxy_session_headers(extra_http_headers, session.proxy_session_id)
                    session_timezone_id = requested_timezone_id(session.browser_settings)
            browser_state = await self._create_browser_state(
                proxy_location=proxy_location,
                url=task.url,
                task_id=task.task_id,
                # Pin the engine under the workflow_run_id for a workflow-owned task so it shares one
                # selection owner (and one flag distinct_id/property) with the workflow path. Both go to
                # engine-flag resolution only — workflow_run_id is still kept out of browser-context
                # creation here to preserve the task path's existing download-dir / artifact behavior.
                engine_run_key=canonical_run_key(workflow_run_id=task.workflow_run_id, task_id=task.task_id),
                engine_workflow_run_id=task.workflow_run_id,
                workflow_permanent_id=task.workflow_permanent_id,
                organization_id=task.organization_id,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=task.cdp_connect_headers,
                browser_address=task.browser_address,
                browser_session_id=browser_session_id,
                timezone_id=session_timezone_id,
            )

            if browser_session_id:
                published = await app.PERSISTENT_SESSIONS_MANAGER.set_browser_state(
                    browser_session_id,
                    browser_state,
                    organization_id=task.organization_id,
                    may_publish=self._session_publication_guard(task.workflow_run_id),
                )
                if not published and task.workflow_run_id:
                    await self._reject_stale_session_browser(task.workflow_run_id, browser_state)

        if task.workflow_run_id and not self._publish_run_browser(
            task.workflow_run_id, browser_state, exclusive=created_exclusive_browser
        ):
            await self._reject_superseded_publication(
                task.workflow_run_id, browser_state, exclusive=created_exclusive_browser
            )
        self._alias_task(task.task_id, task.workflow_run_id, browser_state)
        await _bind_browser_run(
            browser_state,
            task.workflow_run_id,
            task_id=task.task_id,
            organization_id=task.organization_id,
            browser_session_id=browser_session_id,
        )

        # The URL here is only used when creating a new page, and not when using an existing page.
        # This will make sure browser_state.page is not None.
        try:
            await browser_state.get_or_create_page(
                url=task.url,
                proxy_location=proxy_location,
                task_id=task.task_id,
                workflow_permanent_id=task.workflow_permanent_id,
                organization_id=task.organization_id,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=task.cdp_connect_headers,
                browser_address=task.browser_address,
                # Keep quarantine deduplication on the workflow run without changing browser-context scoping.
                navigation_run_id=task.workflow_run_id or task.task_id,
                browser_session_id=browser_session_id,
                before_navigation=before_navigation,
            )
        except FailedToNavigateToUrl as start_error:
            if not await _hand_over_failed_start(start_error, browser_state, on_failed_start):
                raise
        await self._start_frame_publisher(
            browser_state=browser_state,
            workflow_run_id=task.workflow_run_id,
            task_id=task.task_id,
            organization_id=task.organization_id,
        )
        # A workflow block running a task on a browser session acquires here, never through
        # get_or_create_for_workflow_run, so this is where that run's receipt is recorded.
        if browser_session_id and task.workflow_run_id and task.organization_id:
            try:
                workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                    task.workflow_run_id, organization_id=task.organization_id
                )
            except Exception:
                workflow_run = None
                LOG.warning("Could not load the workflow run for its timezone receipt", exc_info=True)
            if workflow_run is not None:
                await _record_run_timezone_receipt(
                    workflow_run, browser_state, browser_session_id=browser_session_id, inherited=False
                )
        return await _on_browser_state_acquired(
            browser_state,
            task.workflow_run_id,
            live_run_ids=self._live_run_ids_sharing(browser_state),
            task_id=task.task_id,
            organization_id=task.organization_id,
            browser_session_id=browser_session_id,
            manager=self,
        )

    async def get_or_create_for_workflow_run(
        self,
        workflow_run: WorkflowRun,
        url: str | None = None,
        browser_session_id: str | None = None,
        browser_profile_id: str | None = None,
        navigate: bool = True,
        browser_session_runnable_id: str | None = None,
        browser_session_runnable_generation_id: str | None = None,
        before_navigation: Callable[[BrowserState], None] | None = None,
        on_failed_start: Callable[[FailedToNavigateToUrl], None] | None = None,
    ) -> BrowserState:
        parent_workflow_run_id = workflow_run.parent_workflow_run_id
        workflow_run_id = workflow_run.workflow_run_id
        if browser_profile_id is None:
            browser_profile_id = workflow_run.browser_profile_id

        # Shared run/task/SDK attachment boundary; route guards remain early 403s.
        with _credential_use_refusal():
            await app.AGENT_FUNCTION.enforce_workflow_run_credential_use(
                None,
                workflow_run_id,
                organization_id=workflow_run.organization_id,
                browser_profile_id=browser_profile_id,
                browser_session_id=browser_session_id,
                requested_by=workflow_run.requested_by,
            )

        context = skyvern_context.current()
        # A synthetic run never begins the session; only an explicit runnable can acquire it.
        owner_fallback_id = None if context is not None and context.workflow_run_is_synthetic else workflow_run_id
        expected_runnable_id = (
            browser_session_runnable_id
            or (context.browser_session_runnable_id if context else None)
            or owner_fallback_id
        )
        acquire = not browser_session_id or expected_runnable_id is not None

        # Check own cache entry first so navigate_to_url is only called on the first step.
        # Don't pass parent_workflow_run_id here — that lookup is deferred to the block
        # below so PBS runs don't accidentally inherit the parent's browser.
        browser_state = self.get_for_workflow_run(workflow_run_id=workflow_run_id)
        lost_external_browser = False
        if browser_state:
            if browser_session_id and not browser_state.is_connected():
                raise_if_browser_connection_lost(browser_state, workflow_run_id=workflow_run_id)
                lost_external_browser = is_external_browser_state(browser_state)
                LOG.warning(
                    "Cached persistent-session browser state for workflow run is disconnected; reconnecting",
                    workflow_run_id=workflow_run_id,
                    browser_session_id=browser_session_id,
                )
                if self.pages.get(workflow_run_id) is browser_state:
                    self.pages.pop(workflow_run_id, None)
                    self._forget_run_publication(workflow_run_id, browser_state)
                browser_state = None
            else:
                LOG.debug("Returning cached browser state for workflow run", workflow_run_id=workflow_run_id)
                self._adopt_run_resources(workflow_run_id, browser_state)
                return await _on_browser_state_acquired(
                    browser_state,
                    workflow_run_id,
                    parent_workflow_run_id,
                    self._live_run_ids_sharing(browser_state),
                    organization_id=workflow_run.organization_id,
                    browser_session_id=browser_session_id,
                    acquire=acquire,
                    handoff=browser_state.active_run_owner not in (None, workflow_run_id),
                    manager=self,
                )

        # When an explicit browser_session_id is provided (e.g. from a workflow
        # trigger block), skip the parent workflow lookup so the child uses the
        # specified persistent session instead of inheriting the parent's browser.
        # Note: at this point workflow_run_id is guaranteed not in self.pages (caught above),
        # so the call below can only match via parent_workflow_run_id.
        if not browser_session_id:
            browser_state = self.get_for_workflow_run(
                workflow_run_id=workflow_run_id, parent_workflow_run_id=parent_workflow_run_id
            )
            if browser_state:
                if browser_state.active_run_owner is not None:
                    raise_if_browser_connection_lost(browser_state, workflow_run_id=workflow_run_id)
                # A parent_workflow_run_id entry is shared by every child run of the same parent.
                # Independent children dispatched to one long-lived worker (e.g. a sequential
                # fan-out) can therefore find an earlier, already-completed sibling's torn-down
                # browser here. This early-return path skips get_or_create_page, so returning a
                # page-less state would fail the run's first browser block with a missing page.
                working_page = await browser_state.get_working_page()
                if working_page is None and await _inherited_browser_transport_alive(browser_state):
                    # The inherited browser is still live but its last valid tab was closed
                    # (e.g. a use_parent_browser_session child whose prior run closed the last
                    # page). Recreate a page in the SAME context so the child keeps the parent's
                    # cookies/session, instead of orphaning the live browser and starting fresh.
                    # Liveness is actively probed (not just is_connected()'s cached flags) so a
                    # transport that died while idle falls through to a fresh browser (SKY-13389).
                    LOG.info(
                        "Inherited parent browser is live but has no working page; recreating a page in the same context",
                        workflow_run_id=workflow_run_id,
                        parent_workflow_run_id=parent_workflow_run_id,
                    )
                    await browser_state.get_or_create_page(
                        proxy_location=workflow_run.proxy_location,
                        workflow_run_id=workflow_run_id,
                        workflow_permanent_id=workflow_run.workflow_permanent_id,
                        organization_id=workflow_run.organization_id,
                        extra_http_headers=workflow_run.extra_http_headers,
                        cdp_connect_headers=workflow_run.cdp_connect_headers,
                        browser_address=workflow_run.browser_address,
                        browser_profile_id=browser_profile_id,
                    )
                    working_page = await browser_state.get_working_page()
                if browser_state.active_run_owner is not None:
                    raise_if_browser_connection_lost(browser_state, workflow_run_id=workflow_run_id)
                if working_page is not None and browser_state not in self._retired_browser_states:
                    # always keep the browser state for the workflow run and the parent workflow run synced
                    if not self._publish_run_browser(workflow_run_id, browser_state, exclusive=False):
                        await self._reject_superseded_publication(workflow_run_id, browser_state, exclusive=False)
                    if parent_workflow_run_id:
                        self.pages[parent_workflow_run_id] = browser_state
                    # The workflow-run streaming endpoint reads ``{workflow_run_id}.png``, so the
                    # child needs its own publisher even when reusing the parent's browser state —
                    # the parent's publisher writes a different key.
                    await self._start_frame_publisher(
                        browser_state=browser_state,
                        workflow_run_id=workflow_run_id,
                        organization_id=workflow_run.organization_id,
                    )
                    await _record_run_timezone_receipt(
                        workflow_run, browser_state, browser_session_id=None, inherited=True
                    )
                    try:
                        return await _on_browser_state_acquired(
                            browser_state,
                            workflow_run_id,
                            parent_workflow_run_id,
                            self._live_run_ids_sharing(browser_state),
                            organization_id=workflow_run.organization_id,
                            browser_session_id=browser_session_id,
                            handoff=browser_state.active_run_owner is not None,
                            manager=self,
                        )
                    except MissingBrowserState:
                        if self.pages.get(workflow_run_id) is browser_state:
                            self.pages.pop(workflow_run_id, None)
                            self._forget_run_publication(workflow_run_id, browser_state)
                        raise
                # The inherited state is genuinely torn down (disconnected and page-less).
                # Drop the stale entry and fall through to create a fresh browser for this run.
                LOG.warning(
                    "Inherited parent browser state is torn down; creating a fresh browser",
                    workflow_run_id=workflow_run_id,
                    parent_workflow_run_id=parent_workflow_run_id,
                )
                for stale_key in (workflow_run_id, parent_workflow_run_id):
                    if stale_key and self.pages.get(stale_key) is browser_state:
                        self.pages.pop(stale_key, None)
                        self._forget_run_publication(stale_key, browser_state)
                browser_state = None

        session_backed_state = False
        if browser_session_id:
            expected_runnable_generation_id = browser_session_runnable_generation_id or (
                context.browser_session_runnable_generation_id if context else None
            )
            download_run_id = (
                resolve_run_download_id(skyvern_context.current(), fallback_run_id=workflow_run.workflow_run_id)
                or workflow_run.workflow_run_id
            )
            LOG.info(
                "Getting browser state for workflow run from persistent sessions manager",
                browser_session_id=browser_session_id,
            )
            generation_kwargs: _BrowserStateGenerationKwargs = {}
            if expected_runnable_generation_id is not None:
                generation_kwargs["expected_runnable_generation_id"] = expected_runnable_generation_id
            async with self.acquiring_session_runnable(expected_runnable_id):
                browser_state = await app.PERSISTENT_SESSIONS_MANAGER.get_browser_state(
                    browser_session_id,
                    organization_id=workflow_run.organization_id,
                    acquire=expected_runnable_id is not None,
                    expected_runnable_id=expected_runnable_id,
                    download_run_id=download_run_id,
                    task_id=None,
                    workflow_run_id=workflow_run.workflow_run_id,
                    url=url,
                    workflow_permanent_id=workflow_run.workflow_permanent_id,
                    **generation_kwargs,
                )
                if browser_state is not None:
                    LOG.info("Used to occupy browser session here", browser_session_id=browser_session_id)
                    _retain_run_dialog_answers(
                        browser_state,
                        workflow_run_id,
                        parent_workflow_run_id,
                        self._live_run_ids_sharing(browser_state),
                    )
                    # An SDK-minted synthetic run only reads a session owned by another runnable.
                    # It cannot rebind that runnable's download directory or acquire a cleanup lease.
                    if expected_runnable_id is not None:
                        await _rebind_pbs_download_dir(browser_state, download_run_id, browser_session_id)
                        self._store_session_lease(
                            workflow_run.workflow_run_id,
                            _PersistentSessionLease(
                                session_id=browser_session_id,
                                organization_id=workflow_run.organization_id,
                                runnable_id=expected_runnable_id,
                                runnable_generation_id=expected_runnable_generation_id,
                                browser_state=browser_state,
                            ),
                        )
            if browser_state is None:
                LOG.warning(
                    "Browser state not found in persistent sessions manager", browser_session_id=browser_session_id
                )
            else:
                session_backed_state = True
                # Register before the first goto, as the creation path below does: a navigation
                # failure here raises past the registry write at the end of this method, and every
                # later block of the run would then find an empty registry and report a missing
                # browser instead of the navigation failure.
                if not self._publish_run_browser(workflow_run_id, browser_state, exclusive=False):
                    await self._reject_superseded_publication(workflow_run_id, browser_state, exclusive=False)
                page = await browser_state.get_working_page()
                if page:
                    if url and navigate:
                        await _bind_browser_run(
                            browser_state,
                            workflow_run_id,
                            organization_id=workflow_run.organization_id,
                            browser_session_id=browser_session_id,
                            acquire=acquire,
                        )
                        if before_navigation is not None:
                            before_navigation(browser_state)
                        try:
                            await _navigate_start(browser_state, page, url, on_failed_start)
                        except FailedToNavigateToUrl as nav_exc:
                            if not _is_cached_cdp_drop_error(nav_exc):
                                raise
                            if not app.PERSISTENT_SESSIONS_MANAGER.supports_evict_and_reconnect():
                                # Default OSS impl: ``get_browser_state`` is an in-memory
                                # dict lookup, so an evict would tear down the only cached
                                # BrowserState without any way to reconnect — and would
                                # break profile/video cleanup at ``close_session`` later.
                                # Re-raise the original navigation error untouched.
                                raise
                            LOG.warning(
                                "Cached browser CDP appears dead at first goto — evicting and reconnecting once",
                                browser_session_id=browser_session_id,
                                workflow_run_id=workflow_run.workflow_run_id,
                                error_message=nav_exc.error_message,
                            )
                            await app.PERSISTENT_SESSIONS_MANAGER.evict_cached_browser_state(
                                browser_session_id,
                                organization_id=workflow_run.organization_id,
                                expected=browser_state,
                            )
                            # The evicted state's CDP is dead, so it must not stay registered for
                            # the run once the reconnect below replaces or fails to replace it.
                            if browser_state is not None and self.pages.get(workflow_run_id) is browser_state:
                                self.pages.pop(workflow_run_id, None)
                                self._forget_run_publication(workflow_run_id, browser_state)
                            browser_state = await app.PERSISTENT_SESSIONS_MANAGER.get_browser_state(
                                browser_session_id,
                                organization_id=workflow_run.organization_id,
                                acquire=expected_runnable_id is not None,
                                expected_runnable_id=expected_runnable_id,
                                download_run_id=download_run_id,
                                task_id=None,
                                workflow_run_id=workflow_run.workflow_run_id,
                                url=url,
                                workflow_permanent_id=workflow_run.workflow_permanent_id,
                                **generation_kwargs,
                            )
                            if browser_state is None:
                                raise
                            if not self._publish_run_browser(workflow_run_id, browser_state, exclusive=False):
                                await self._reject_superseded_publication(
                                    workflow_run_id, browser_state, exclusive=False
                                )
                            _retain_run_dialog_answers(
                                browser_state,
                                workflow_run_id,
                                parent_workflow_run_id,
                                self._live_run_ids_sharing(browser_state),
                            )
                            if expected_runnable_id is not None:
                                self._store_session_lease(
                                    workflow_run.workflow_run_id,
                                    _PersistentSessionLease(
                                        session_id=browser_session_id,
                                        organization_id=workflow_run.organization_id,
                                        runnable_id=expected_runnable_id,
                                        runnable_generation_id=expected_runnable_generation_id,
                                        browser_state=browser_state,
                                    ),
                                )
                                await _rebind_pbs_download_dir(browser_state, download_run_id, browser_session_id)
                            page = await browser_state.get_working_page()
                            if page is not None:
                                await _bind_browser_run(
                                    browser_state,
                                    workflow_run_id,
                                    organization_id=workflow_run.organization_id,
                                    browser_session_id=browser_session_id,
                                    acquire=acquire,
                                )
                                if before_navigation is not None:
                                    before_navigation(browser_state)
                                await _navigate_start(browser_state, page, url, on_failed_start)
                            else:
                                # The fresh CDP connection has no working page (e.g. the
                                # prior context closed its last tab during the dead-CDP
                                # window). The outer ``get_or_create_page`` below mirrors
                                # the normal-path behavior and will produce a page +
                                # navigate to ``url``, so don't fail a recoverable
                                # session here — fall through.
                                LOG.info(
                                    "Recovered PBS reconnect has no working page — deferring to get_or_create_page",
                                    browser_session_id=browser_session_id,
                                    workflow_run_id=workflow_run.workflow_run_id,
                                )
                else:
                    LOG.warning("Browser state has no page", workflow_run_id=workflow_run.workflow_run_id)

        proxy_location = workflow_run.proxy_location
        extra_http_headers = workflow_run.extra_http_headers
        launched_session: PersistentBrowserSession | None = None
        created_exclusive_browser = False
        profile_read_only = False
        if browser_state is None:
            created_exclusive_browser = not browser_session_id and not workflow_run.browser_address
            LOG.info(
                "Creating browser state for workflow run",
                sampling=True,
                workflow_run_id=workflow_run.workflow_run_id,
                browser_profile_id=browser_profile_id or "none",
            )
            # A session's browser launches with the session's own settings; a caller-supplied address is never changed.
            launch_timezone_id = (
                None
                if browser_session_id or workflow_run.browser_address
                else requested_timezone_id(workflow_run.browser_settings)
            )
            if browser_session_id and workflow_run.organization_id:
                session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
                    browser_session_id, workflow_run.organization_id
                )
                if lost_external_browser or is_external_cdp_session(session):
                    raise lost_external_browser_error(session)
                if session:
                    if session.proxy_location is not None:
                        proxy_location = session.proxy_location
                    extra_http_headers = _merge_proxy_session_headers(extra_http_headers, session.proxy_session_id)
                    launch_timezone_id = requested_timezone_id(session.browser_settings)
                    launched_session = session
                    profile_read_only = session.profile_read_only
            browser_state = await self._create_browser_state(
                proxy_location=proxy_location,
                url=url,
                workflow_run_id=workflow_run.workflow_run_id,
                workflow_permanent_id=workflow_run.workflow_permanent_id,
                organization_id=workflow_run.organization_id,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=workflow_run.cdp_connect_headers,
                browser_address=workflow_run.browser_address,
                browser_profile_id=browser_profile_id,
                profile_read_only=profile_read_only,
                browser_session_id=browser_session_id,
                user_browser_type=read_browser_type(workflow_run),
                timezone_id=launch_timezone_id,
                profile_export_fork=bool(
                    launched_session and browser_profile_id and launched_session.generate_browser_profile
                ),
            )

            if browser_session_id:
                published = await app.PERSISTENT_SESSIONS_MANAGER.set_browser_state(
                    browser_session_id,
                    browser_state,
                    organization_id=workflow_run.organization_id,
                    may_publish=self._session_publication_guard(workflow_run_id),
                )
                if not published:
                    await self._reject_stale_session_browser(workflow_run_id, browser_state)
        elif session_backed_state and browser_session_id and browser_profile_id:
            await _record_session_profile_receipt(
                browser_state,
                browser_session_id=browser_session_id,
                workflow_run=workflow_run,
                browser_profile_id=browser_profile_id,
            )

        if not self._publish_run_browser(workflow_run_id, browser_state, exclusive=created_exclusive_browser):
            await self._reject_superseded_publication(
                workflow_run_id, browser_state, exclusive=created_exclusive_browser
            )
        # Only sync the parent's entry when the child is sharing the parent's
        # browser.  When an explicit browser_session_id is provided the child
        # has its own browser, and overwriting the parent's entry would break
        # subsequent parent blocks.
        if parent_workflow_run_id and not browser_session_id:
            self.pages[parent_workflow_run_id] = browser_state
            app.WORKFLOW_CONTEXT_MANAGER.note_browser_use(browser_state, parent_workflow_run_id)

        # The URL here is only used when creating a new page, and not when using an existing page.
        # This will make sure browser_state.page is not None.
        await _bind_browser_run(
            browser_state,
            workflow_run_id,
            organization_id=workflow_run.organization_id,
            browser_session_id=browser_session_id,
            acquire=acquire,
        )
        # When navigate is False, the URL has already been used for proxy selection in
        # _create_browser_state above; we skip navigation so the caller (e.g. a generated
        # script) performs the first goto itself, avoiding a redundant page load.
        try:
            await browser_state.get_or_create_page(
                url=url if navigate else None,
                proxy_location=proxy_location,
                workflow_run_id=workflow_run.workflow_run_id,
                workflow_permanent_id=workflow_run.workflow_permanent_id,
                organization_id=workflow_run.organization_id,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=workflow_run.cdp_connect_headers,
                browser_address=workflow_run.browser_address,
                browser_profile_id=browser_profile_id,
                browser_session_id=browser_session_id,
                before_navigation=before_navigation,
            )
        except FailedToNavigateToUrl as start_error:
            if not await _hand_over_failed_start(start_error, browser_state, on_failed_start):
                raise
        if launched_session is not None and requested_timezone_id(launched_session.browser_settings) is not None:
            await record_session_timezone_receipt(launched_session, await browser_state.get_working_page())
        await _record_run_timezone_receipt(
            workflow_run,
            browser_state,
            browser_session_id=browser_session_id,
            inherited=False,
            session=launched_session,
        )
        await self._start_frame_publisher(
            browser_state=browser_state,
            workflow_run_id=workflow_run.workflow_run_id,
            organization_id=workflow_run.organization_id,
        )
        return await _on_browser_state_acquired(
            browser_state,
            workflow_run_id,
            parent_workflow_run_id,
            self._live_run_ids_sharing(browser_state),
            organization_id=workflow_run.organization_id,
            browser_session_id=browser_session_id,
            acquire=acquire,
            manager=self,
        )

    def share_run_browser(self, from_workflow_run_id: str, to_workflow_run_id: str) -> None:
        """Makes one run's open browser another's too, for nested runs on a machine that has a single browser. Runs
        look only one parent up, so a browser opened two levels away would otherwise be opened twice."""
        browser_state = self.get_for_workflow_run(from_workflow_run_id)
        if browser_state is None or self.pages.get(to_workflow_run_id) is browser_state:
            return
        self.pages[to_workflow_run_id] = browser_state
        app.WORKFLOW_CONTEXT_MANAGER.note_browser_use(browser_state, to_workflow_run_id)

    def get_for_workflow_run(
        self, workflow_run_id: str, parent_workflow_run_id: str | None = None
    ) -> BrowserState | None:
        # Priority: parent first, then own entry.
        # Callers that need to avoid parent inheritance must omit parent_workflow_run_id.
        # See get_or_create_for_workflow_run() for the two-phase lookup pattern.
        key = (
            parent_workflow_run_id
            if parent_workflow_run_id and parent_workflow_run_id in self.pages
            else workflow_run_id
        )
        state = self.pages.get(key)
        if state is None or self.is_local_browser_state_retired(state):
            return None
        if self._held_session_id_for_lookup(key, state) is not None:
            return None
        if key == workflow_run_id:
            # Take over the entry for the registered execution so a superseded one cannot close it.
            self._adopt_run_resources(workflow_run_id, state)
        return state

    def set_video_artifact_for_task(self, task: Task, artifacts: list[VideoArtifact]) -> None:
        for run_key in (task.workflow_run_id, task.task_id):
            if run_key and run_key in self.pages:
                self.pages[run_key].browser_artifacts.video_artifacts = artifacts
                return

        raise MissingBrowserState(
            task_id=task.task_id,
            workflow_run_id=task.workflow_run_id,
            detected_at=datetime.now(UTC),
            failure_reason="browser_state_registry_lookup_miss",
        )

    async def get_video_artifacts(
        self,
        browser_state: BrowserState,
        task_id: str = "",
        workflow_id: str = "",
        workflow_run_id: str = "",
        finalize: bool = True,
    ) -> list[VideoArtifact]:
        if len(browser_state.browser_artifacts.video_artifacts) == 0:
            # Empty is the expected state on browsers with no local Playwright recording
            # (vendor/CDP/persistent sessions) until finalize time, when vendor recordings
            # have been attached and a still-empty list means the recording is missing.
            log = LOG.warning if finalize else LOG.debug
            log(
                "Video data not found for task",
                task_id=task_id,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
            )
            return []

        display_recorder = browser_state.browser_artifacts._display_recorder
        display_video_artifact = (
            display_recorder.video_artifact if isinstance(display_recorder, DisplayRecorder) else None
        )
        # The whole-display recording is the legacy index-0 recording: per-step syncs read its current
        # (growing) bytes and terminal finalize remuxes the SAME artifact/id, exactly like a Playwright
        # per-page recording. It additionally finalizes once its recorder has stopped even when a deferred
        # stream left finalize=False, so the deferred-close upload is finalized rather than a partial prefix.
        display_recorder_stopped = isinstance(display_recorder, DisplayRecorder) and display_recorder.is_stopped

        for video_artifact in browser_state.browser_artifacts.video_artifacts:
            finalize_this = finalize or (video_artifact is display_video_artifact and display_recorder_stopped)
            path = video_artifact.video_path
            if path and os.path.exists(path=path):
                is_webm = path.lower().endswith(".webm")
                if finalize_this and is_webm:
                    async with prepare_recording_for_upload(path) as prepared:
                        with open(prepared.path, "rb") as f:
                            video_artifact.video_data = f.read()
                        video_artifact.video_file_extension = prepared.file_extension
                else:
                    # Non-WebM sources are already container-valid; per-step WebM snapshots are still incomplete.
                    with open(path, "rb") as f:
                        video_artifact.video_data = f.read()
                    video_artifact.video_file_extension = os.path.splitext(path)[1].lstrip(".").lower() or "webm"
            else:
                LOG.debug(
                    "Video path not found",
                    task_id=task_id,
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                    video_path=path,
                )

        return browser_state.browser_artifacts.video_artifacts

    def snapshot_recording_prefixes(
        self,
        browser_state: BrowserState,
        task_id: str = "",
    ) -> list[RecordingPrefixSnapshot] | None:
        """Plan a per-step recording sync without reading any bytes.

        Mirrors the per-step branch of ``get_video_artifacts(finalize=False)`` for the shipped Playwright
        per-page recording: returns ``[]`` when there is nothing to sync, a per-artifact prefix plan (a
        size snapshot of each ordinary growing WebM recording) for the fast streaming path, or ``None`` to
        fall back to the byte-based path whenever an artifact is non-WebM, not yet registered, or missing on
        disk.

        The single admitted non-WebM source is the whole-display recorder's own fragmented-MP4 artifact
        (SKY-15466): a fragmented MP4 grows append-only, so streaming ``[0, len)`` is a valid decodable
        prefix exactly like a growing WebM. Eligibility is gated on the explicit producer signal — the
        artifact is the live ``DisplayRecorder``'s owned ``video_artifact`` — never on the ``.mp4`` extension
        alone, so unrelated ``.mp4`` sources and the stopped-recorder finalization case keep the byte path.
        """
        video_artifacts = browser_state.browser_artifacts.video_artifacts
        if len(video_artifacts) == 0:
            return []

        display_recorder = browser_state.browser_artifacts._display_recorder
        owned_mp4_artifact = (
            display_recorder.video_artifact
            if isinstance(display_recorder, DisplayRecorder) and not display_recorder.is_stopped
            else None
        )

        snapshots: list[RecordingPrefixSnapshot] = []
        for video_artifact in video_artifacts:
            path = video_artifact.video_path
            if not video_artifact.video_artifact_id or not path or not os.path.exists(path=path):
                return None
            is_webm = path.lower().endswith(".webm")
            is_owned_growing_mp4 = video_artifact is owned_mp4_artifact and path.lower().endswith(".mp4")
            if not is_webm and not is_owned_growing_mp4:
                return None
            snapshots.append(
                RecordingPrefixSnapshot(
                    video_artifact_id=video_artifact.video_artifact_id,
                    path=path,
                    prefix_len=os.path.getsize(path),
                )
            )
        return snapshots

    async def get_har_data(
        self,
        browser_state: BrowserState,
        task_id: str = "",
        workflow_id: str = "",
        workflow_run_id: str = "",
    ) -> bytes:
        artifacts = browser_state.browser_artifacts if browser_state else None
        path = artifacts.har_path if artifacts else None
        recording = artifacts._run_network_recordings.pop(workflow_run_id or task_id, None) if artifacts else None
        if not path and recording is None and not BrowserContextFactory.records_har():
            return b""
        if artifacts:
            har_data: bytes | None = None
            if isinstance(recording, RunNetworkRecording):
                har_data = await recording.finish()
            elif path and (har_data := artifacts._network_recording):
                artifacts._network_recording = None
            if har_data:
                try:
                    inputs_by_run = app.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_browser(
                        browser_state, workflow_run_id or None
                    )
                    values = {value for inputs in inputs_by_run for value in inputs}
                    if not values:
                        return har_data
                    return await asyncio.to_thread(scrub_redacted_values_from_har, har_data, values)
                except Exception as error:
                    # Only the type: the text of an error can quote the recording.
                    LOG.warning(
                        "Network recording scrub failed; storing no recording",
                        workflow_run_id=workflow_run_id or None,
                        task_id=task_id or None,
                        error_type=type(error).__name__,
                    )
                    return b""
        LOG.warning(
            "HAR data not found for task",
            task_id=task_id,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
        )
        return b""

    async def get_browser_console_log(
        self,
        browser_state: BrowserState,
        task_id: str = "",
        workflow_id: str = "",
        workflow_run_id: str = "",
    ) -> bytes:
        if browser_state.browser_artifacts.browser_console_log_path is None:
            LOG.warning(
                "browser console log not found for task",
                task_id=task_id,
                workflow_id=workflow_id,
                workflow_run_id=workflow_run_id,
            )
            return b""

        browser_log = await browser_state.browser_artifacts.read_browser_console_log()
        if not browser_log:
            return browser_log
        # Every run that used this browser wrote into this one file, and each of them stores it.
        try:
            contexts = app.WORKFLOW_CONTEXT_MANAGER
            run_id = workflow_run_id or None
            secret_values = contexts.shared_browser_secret_values(browser_state, run_id)
            inputs_by_run = contexts.redacted_values_for_browser(browser_state, run_id)
            if not secret_values and not any(inputs_by_run):
                return browser_log
            # An input can be a part of a sign-in link, which the run's own scrub would then miss.
            secret_values |= contexts.runtime_secret_values_for_artifacts(run_id)
            placeholder_ids = contexts.registered_placeholder_ids_for_run(run_id)
            return await asyncio.to_thread(
                scrub_shared_console_log, browser_log, secret_values, inputs_by_run, placeholder_ids
            )
        except Exception:
            # The values come from other runs too, and none of them may stop this run's cleanup.
            LOG.warning(
                "Console log scrub failed; withholding the log",
                workflow_run_id=workflow_run_id or None,
                task_id=task_id or None,
                exc_info=True,
            )
            return REDACTION_FAILED_STUB

    async def close(self) -> None:
        LOG.info("Closing BrowserManager")
        renewer = self._session_activity_renewer
        if renewer is not None:
            self._session_activity_renewer = None
            renewer.cancel()
            # Awaited, not just cancelled: an unawaited stamp can still be mid-write and would land
            # after teardown, holding a browser this process has stopped driving.
            try:
                await renewer
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
        # Stop all streaming frame publishers before closing browsers so CDP
        # sessions detach cleanly. Cancellation here is best-effort and must
        # not block manager shutdown.
        for stream_key in list(self._frame_publishers.keys()):
            publisher = self._frame_publishers.pop(stream_key, None)
            if publisher is None:
                continue
            try:
                await publisher.stop()
            except Exception:
                LOG.debug(
                    "CDP frame publisher stop raised during manager close; ignored",
                    stream_key=stream_key,
                    exc_info=True,
                )
        for browser_state in self.pages.values():
            await browser_state.close()
        self.pages = dict()
        self._run_publications.clear()
        self._displaced_run_publications.clear()
        self._session_lease_owners.clear()
        for run_key in list(self._engine_owners):
            await self._drop_engine_owner(run_key)
        LOG.info("BrowserManger is closed")

    async def cleanup_for_task(
        self,
        task_id: str,
        close_browser_on_completion: bool = True,
        browser_session_id: str | None = None,
        organization_id: str | None = None,
    ) -> BrowserState | None:
        """
        Developer notes: handle errors here. Do not raise error from this function.
        If error occurs, log it and address the cleanup error.
        """
        LOG.info("Cleaning up for task")
        session_lease = self._persistent_session_leases.get(task_id)
        await self._drop_engine_owner(task_id)
        await self._finish_run_recordings(task_id, self.pages.get(task_id))
        browser_state_to_close = self.pages.pop(task_id, None)
        if browser_state_to_close:
            browser_state_to_close.mark_run_released()
            # Stop tracing before closing the browser if tracing is enabled
            if browser_state_to_close.browser_context and browser_state_to_close.browser_artifacts.traces_dir:
                trace_path = f"{browser_state_to_close.browser_artifacts.traces_dir}/{task_id}.zip"
                await browser_state_to_close.browser_context.tracing.stop(path=trace_path)
                LOG.info("Stopped tracing", trace_path=trace_path)
            # Standalone-task only: a workflow-owned task's publisher is keyed
            # by ``workflow_run_id`` (see ``_resolve_stream_key``) and is stopped
            # by ``cleanup_for_workflow_run``. Passing ``task_id`` here is the
            # honest signal — it hits ``{task_id}.png`` for standalone tasks
            # and is a deliberate no-op for workflow tasks.
            await self._stop_frame_publisher(task_id=task_id)
            # A state backing a persistent session stays cached in the sessions
            # manager for reuse; its driver is released when the session closes.
            await browser_state_to_close.close(
                close_browser_on_completion=close_browser_on_completion,
                release_driver=False if browser_session_id else None,
            )
        LOG.info("Task is cleaned up")

        if browser_session_id:
            if organization_id:
                released = await self._release_persistent_session(
                    browser_session_id,
                    organization_id,
                    session_lease,
                    task_id,
                )
                if released:
                    self._discard_session_lease(task_id, session_lease)
                LOG.info("Released browser session", browser_session_id=browser_session_id)
            else:
                LOG.warning("Organization ID not specified, cannot release browser session", task_id=task_id)

        # Whole-display recorder orphan sweep: reap a recorder whose per-browser release was bypassed by a
        # mid-run cancel/crash. Gated on the terminal-CLOSE path only — on keep-open
        # (close_browser_on_completion=False) the recorder is intentionally still live and must not be
        # stopped. The local MP4 is intentionally left under VIDEO_PATH (matching Playwright's file
        # lifetime): the terminal upload reads it AFTER this cleanup returns, so unlinking here would
        # truncate the recording.
        if close_browser_on_completion:
            await stop_display_recorders_for_owner(task_id)

        return browser_state_to_close

    async def _finish_run_recordings(
        self, run_id: str, browser_state: BrowserState | None, child_run_ids: Iterable[str] = ()
    ) -> None:
        """End the run's recording before its session goes to the next run, whose traffic it would also hold."""
        leases = [self._persistent_session_leases.get(key) for key in (run_id, *child_run_ids)]
        for state in {browser_state, *(lease.browser_state for lease in leases if lease is not None)}:
            if state is not None:
                await finish_run_recording(state, run_id)
                if state is not browser_state:
                    drop_run_recording(state, run_id)

    def _live_run_ids_sharing(self, browser_state: BrowserState) -> set[str]:
        """Workflow runs live in this process that hold this exact state: an acquiring run's whole
        ancestor chain when nested runs share a browser, rather than only the parent and root it can
        name, and a live sibling on the same browser too."""
        return {
            page_id
            for page_id, state in self.pages.items()
            if page_id.startswith(_WORKFLOW_RUN_KEY_PREFIX)
            and state is browser_state
            and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(page_id)
        }

    def _shared_with_another_workflow_run(self, workflow_run_id: str, browser_state_to_close: BrowserState) -> bool:
        # NON-PBS ONLY. Python-object sharing of an ephemeral BrowserState is process-local, so an
        # alias may veto the terminal close only when it denotes ANOTHER workflow run that is
        # currently live in THIS process and legitimately shares this exact state (parent/child
        # use_parent_browser_session). Three qualifications, all required:
        #   1. another run's key (wr_ prefix, not our own) — same-run task/script aliases never share;
        #   2. object identity — it points at the exact state we are about to close;
        #   3. that run is live here — it still has a workflow-run context. A remote/finished/ghost
        #      parent whose key was forward-synced into this process, or a never-cleaned
        #      synthetic-run key, has no context and must not veto the close, or the browser
        #      would outlive every run in this process.
        # PBS lifetime is distributed (runnable_id + generation CAS across processes) and is governed
        # elsewhere: close is force-gated off (close_browser_on_completion=False) and release goes
        # through the expected-owner CAS. This local-liveness predicate must never decide PBS close.
        return any(
            page_id != workflow_run_id
            and page_id.startswith(_WORKFLOW_RUN_KEY_PREFIX)
            and browser_state is browser_state_to_close
            and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(page_id)
            for page_id, browser_state in self.pages.items()
        )

    async def cleanup_for_workflow_run(
        self,
        workflow_run_id: str,
        task_ids: list[str],
        close_browser_on_completion: bool = True,
        browser_session_id: str | None = None,
        organization_id: str | None = None,
        child_workflow_run_ids: list[str] | None = None,
        stream_tombstone: _ClosingStreamState | None = None,
    ) -> BrowserCleanupResult:
        LOG.info("Cleaning up for workflow run", sampling=True)
        # Captured before any await. Once a successor registers here, the run's entries are its own, so this
        # cleanup disposes of only what this execution still owns; each later step re-checks with no await between.
        execution_owner = run_owner(workflow_run_id)

        def superseded() -> bool:
            return is_superseded_owner(workflow_run_id, execution_owner) or is_displaced_owner(execution_owner)

        async def hand_over(recording_finalized: bool) -> BrowserCleanupResult:
            # Only what this execution still owns is claimed, with no await; the successor's entries, task aliases
            # and stream tombstone stay. The claimed teardown has no other owner, so it finishes before a cancel.
            cancelled = False
            if execution_owner is not None:
                claim = self.claim_superseded_run_resources(workflow_run_id, execution_owner)
                release = asyncio.ensure_future(self.release_superseded_run_resources(workflow_run_id, claim))
                while not release.done():
                    try:
                        await asyncio.shield(release)
                    except asyncio.CancelledError:
                        cancelled = True
                    except Exception:
                        LOG.warning(
                            "Failed to release a superseded run's browser during cleanup",
                            workflow_run_id=workflow_run_id,
                            exc_info=True,
                        )
            # The caller's own closing tombstone (never a successor's) stops blocking the successor's streams, also
            # when a cancel arrived during the release above.
            if stream_tombstone is not None:
                release_stream_closing(workflow_run_id, stream_tombstone)
            if cancelled:
                raise asyncio.CancelledError
            return BrowserCleanupResult(browser_state=None, recording_finalized=recording_finalized)

        if superseded():
            return await hand_over(False)
        # No await before the tombstone: a concurrent stream attach either increments first and is
        # observed below, or sees CLOSING. The tombstone also holds the session lease immediately,
        # before deferred-close parameters exist, until complete_stream_teardown releases it.
        mark_stream_closing(workflow_run_id)
        clear_run_dialog_policies((workflow_run_id, *(child_workflow_run_ids or ())))
        browser_state_to_close = self.pages.get(workflow_run_id)
        session_lease = self._persistent_session_leases.get(workflow_run_id)
        displaced_states: list[BrowserState] = []
        for run_key in (workflow_run_id, *(child_workflow_run_ids or ())):
            # The run's own record is retired below with its page entry, so a successor adopting meanwhile keeps it.
            if run_key != workflow_run_id:
                self._run_publications.pop(run_key, None)
            displaced_states.extend(
                self._select_displaced_for_close(run_key, self._displaced_run_publications.pop(run_key, ()))
            )
        # A displaced owner that never claimed (a denied retirement) leaves nothing once the run ends.
        await self._close_displaced(workflow_run_id, displaced_states)
        recording_finalized = False
        finalization_attempted = False

        # Drop the run's pinned engine — the run is ending, so no further browser resource will be
        # created for it. Covers the run, its inherited children, and its tasks.
        for run_key in (workflow_run_id, *(child_workflow_run_ids or ()), *task_ids):
            if run_key == workflow_run_id and superseded():
                continue
            await self._drop_engine_owner(run_key)

        # Pop child workflow_run entries first — these are orphaned because child
        # workflows skip clean_up_workflow. Must happen before the shared check
        # so the task loop can correctly detect when the browser is no longer shared.
        if child_workflow_run_ids:
            for child_id in child_workflow_run_ids:
                self.pages.pop(child_id, None)
                # Child workflows skip their own cleanup, so the publishers
                # started for inherited child runs would otherwise leak until
                # process shutdown. Stop them here.
                await self._stop_frame_publisher(workflow_run_id=child_id)

        if not superseded():
            await self._finish_run_recordings(workflow_run_id, browser_state_to_close, child_workflow_run_ids or ())

        # Dual-stop is intentional and safe: both the explicit
        # ``_stop_frame_publisher`` above and the ``add_on_close`` callback
        # registered in ``_start_frame_publisher`` may fire for the same
        # stream key. ``dict.pop(key, None)`` makes the second pop a no-op.
        streams_active = stream_ref_active(workflow_run_id)

        # Owners whose close was EFFECTIVE (not suppressed by cross-run sharing); only these are swept below.
        sweep_owner_ids: set[str] = set()

        if superseded():
            return await hand_over(recording_finalized)
        if browser_state_to_close:
            if not streams_active:
                # Unpublished before the awaits below, so a successor cannot adopt a browser this cleanup closes.
                if self.pages.get(workflow_run_id) is browser_state_to_close:
                    del self.pages[workflow_run_id]
                self._forget_run_publication(workflow_run_id, browser_state_to_close)
            # If another workflow run still references this browser state (e.g. a
            # parent whose in-memory browser was shared via use_parent_browser_session),
            # skip closing the browser so the parent can continue using it.
            shared = self._shared_with_another_workflow_run(workflow_run_id, browser_state_to_close)
            effective_close = close_browser_on_completion and not shared
            if shared:
                LOG.info(
                    "Browser state is shared with another workflow run, skipping browser close",
                    sampling=True,
                    workflow_run_id=workflow_run_id,
                )
            else:
                browser_state_to_close.mark_run_released()
                if browser_state_to_close.browser_context:
                    clear_context_run_dialog_policies(browser_state_to_close.browser_context)

            # Stop tracing before closing the browser if tracing is enabled.
            # Skip when the browser is shared — Playwright supports only one active
            # tracing session per context, so stopping here would kill the parent's trace.
            if (
                browser_state_to_close.browser_context
                and browser_state_to_close.browser_artifacts.traces_dir
                and not shared
            ):
                trace_path = f"{browser_state_to_close.browser_artifacts.traces_dir}/{workflow_run_id}.zip"
                await browser_state_to_close.browser_context.tracing.stop(path=trace_path)
                LOG.info("Stopped tracing", trace_path=trace_path)

            if streams_active:
                # Defer close until the last stream disconnects. Persist session cookies first: the
                # deferred close() runs after store_browser_session archives the dir, too late for it.
                await persist_session_cookies(
                    browser_state_to_close.browser_context,
                    browser_state_to_close.browser_artifacts.browser_session_dir,
                )
                # The run's browser stays published while streams are attached, so a successor may have adopted it.
                if superseded():
                    return await hand_over(recording_finalized)
                shared_after_cleanup = self._shared_with_another_workflow_run(workflow_run_id, browser_state_to_close)
                deferred_close = close_browser_on_completion and not shared_after_cleanup
                release_driver = False if (shared_after_cleanup or browser_session_id) else None
                owner = (
                    self._matching_session_lease(session_lease, browser_session_id, organization_id)
                    if browser_session_id is not None and organization_id is not None
                    else None
                )
                if owner is None:
                    streams_active = set_deferred_close_params(
                        workflow_run_id,
                        deferred_close,
                        release_driver=release_driver,
                        deferred_browser_state=browser_state_to_close,
                        owner=execution_owner,
                    )
                else:
                    streams_active = set_deferred_close_params(
                        workflow_run_id,
                        deferred_close,
                        release_driver=release_driver,
                        browser_session_id=owner.session_id,
                        organization_id=owner.organization_id,
                        expected_runnable_id=owner.runnable_id,
                        expected_runnable_generation_id=owner.runnable_generation_id,
                        expected_browser_state=owner.browser_state,
                        deferred_browser_state=browser_state_to_close,
                        owner=execution_owner,
                    )
                if not streams_active:
                    effective_close = deferred_close
                    shared = shared_after_cleanup
                    # The streams drained meanwhile, so the close is inline: unpublish before its awaits, as above.
                    if self.pages.get(workflow_run_id) is browser_state_to_close:
                        del self.pages[workflow_run_id]
                    self._forget_run_publication(workflow_run_id, browser_state_to_close)
                elif owner is not None:
                    # The tombstone now owns the immutable lease until its finalizer succeeds.
                    self._discard_session_lease(workflow_run_id, session_lease)
            if streams_active:
                LOG.info(
                    "Deferring browser close — active CDP streams",
                    workflow_run_id=workflow_run_id,
                )
                # Keep the publisher running while streams are attached. The
                # eventual ``close(True)`` fires the on-close callback that
                # stops it; ``close(False)`` is covered by the publisher's
                # own disconnect-driven self-termination.
                # Whole-display recording is per-run and decoupled from the deferred close, so finalize it now:
                # the run is terminal and the activity finally unlinks the file, so a later finalize=False loses it.
                await self._finalize_deferred_display_recording(browser_state_to_close, workflow_run_id, task_ids)
            else:
                # Detach the publisher's CDP session before the Playwright context
                # closes; otherwise the stale session can race the teardown.
                await self._stop_frame_publisher(workflow_run_id=workflow_run_id, browser_state=browser_state_to_close)
                close_succeeded = await browser_state_to_close.close(
                    close_browser_on_completion=effective_close,
                    release_driver=False if (shared or browser_session_id) else None,
                )
                finalization_attempted = effective_close
                recording_finalized = effective_close and bool(close_succeeded)
                if effective_close:
                    sweep_owner_ids.add(workflow_run_id)

        # A deferred close keeps the page and its record published until the finalizer retires both, so a successor
        # adopts the record or displaces this execution's exclusive browser into its own claim.
        if not superseded() and not streams_active:
            self._run_publications.pop(workflow_run_id, None)
            self.pages.pop(workflow_run_id, None)
        for task_id in task_ids:
            # The task list is read by run id, so once superseded it may name a successor's tasks.
            if superseded() and self.pages.get(task_id) is not browser_state_to_close:
                continue
            task_browser_state = self.pages.pop(task_id, None)
            if task_browser_state is None or streams_active:
                continue
            # Compute before the already-finalized continue so a task whose browser IS the run's browser still
            # contributes its (task-id-owned) recorder to the effective-close sweep set.
            shared = self._shared_with_another_workflow_run(task_id, task_browser_state)
            effective_close = close_browser_on_completion and not shared
            if not shared:
                task_browser_state.mark_run_released()
            if effective_close:
                sweep_owner_ids.add(task_id)
            if task_browser_state is browser_state_to_close and finalization_attempted:
                continue
            if shared:
                LOG.info(
                    "Browser state is shared with another workflow run, skipping browser close",
                    sampling=True,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                )
            try:
                if task_browser_state is browser_state_to_close:
                    finalization_attempted = effective_close
                close_succeeded = await task_browser_state.close(
                    close_browser_on_completion=effective_close,
                    release_driver=False if (shared or browser_session_id) else None,
                )
                if task_browser_state is browser_state_to_close and effective_close:
                    recording_finalized = bool(close_succeeded)
            except Exception:
                LOG.info(
                    "Failed to close the browser state from the task block, might because it's already closed.",
                    exc_info=True,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                )
        LOG.info("Workflow run is cleaned up", sampling=True)

        # Orphan sweep: reap recorders whose per-browser release was bypassed by a mid-run cancel/crash so a dead
        # bridge/ffmpeg + display lock never leaks into the next activity. Only ``sweep_owner_ids`` (effective-close
        # owners, accumulated above; empty on keep-open) are swept — a shared/deferred owner's browser is still
        # live, so freeing its display flock would let the next run capture it. The MP4 stays under VIDEO_PATH; the
        # terminal upload reads it after cleanup returns, so unlinking here would truncate it.
        sweep_cancelled = False
        if not streams_active:
            for sweep_owner_id in sweep_owner_ids:
                if sweep_owner_id == workflow_run_id and superseded():
                    continue
                try:
                    await stop_display_recorders_for_owner(sweep_owner_id)
                except asyncio.CancelledError:
                    # Latch a mid-sweep cancel but finish sweeping every sibling owner (else its bridge/flock leaks);
                    # session release + stream teardown below still run once, then re-raise before return.
                    sweep_cancelled = True

        release_complete = True
        # A successor that adopted this run's session holds its lease now.
        if browser_session_id and not streams_active and not superseded():
            if organization_id:
                # Child runs skip their own cleanup, so a lease a nested run took would otherwise keep renewing.
                for child_id in child_workflow_run_ids or ():
                    child_lease = self._matching_session_lease(
                        self._persistent_session_leases.get(child_id), browser_session_id, organization_id
                    )
                    if child_lease not in (None, session_lease) and await self._release_persistent_session(
                        browser_session_id, organization_id, child_lease, child_id
                    ):
                        self._discard_session_lease(child_id, child_lease)
                release_complete = await self._release_persistent_session(
                    browser_session_id,
                    organization_id,
                    session_lease,
                    workflow_run_id,
                )
                if release_complete:
                    self._discard_session_lease(workflow_run_id, session_lease)
                else:
                    self._keep_lease_until_deferred_release(
                        workflow_run_id, session_lease, stream_tombstone, superseded
                    )
                LOG.info("Released browser session", browser_session_id=browser_session_id)
            else:
                LOG.warning(
                    "Organization ID not specified, cannot release browser session", workflow_run_id=workflow_run_id
                )

        if not streams_active and release_complete:
            if not superseded():
                complete_stream_teardown(workflow_run_id)
            elif stream_tombstone is not None:
                complete_owned_stream_teardown(workflow_run_id, stream_tombstone)

        if sweep_cancelled:
            raise asyncio.CancelledError()
        return BrowserCleanupResult(
            browser_state=browser_state_to_close,
            recording_finalized=recording_finalized,
        )

    async def _finalize_deferred_display_recording(
        self, browser_state: BrowserState, workflow_run_id: str, task_ids: list[str]
    ) -> None:
        """Finalize this run's whole-display recorder when its browser close is deferred for an active stream.

        Stops the recorder so the MP4 is complete/uploadable, but KEEPS the display reserved to this owner:
        the browser is still mapped on the shared display, so freeing it now would let a later different-owner
        run acquire the display and capture this tenant's window. The reservation is released only when the
        deferred browser is actually torn down (real_browser_state.close -> release_display_recorder) or at
        process death. Gated on the workflow-tree-owned task set (workflow_run_id or one of its task_ids — a
        task-created browser owns its recorder under the task id) so an inherited/shared browser never has a
        sibling run's recording stopped out from under it. Best-effort and never raising (cancellation still
        propagates, preserving cancellation ownership)."""
        recorder = browser_state.browser_artifacts._display_recorder
        if not isinstance(recorder, DisplayRecorder) or recorder.owner_id not in {workflow_run_id, *task_ids}:
            return
        try:
            await recorder.finalize_keeping_reservation()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.warning(
                "Failed to finalize whole-display recording on deferred close",
                workflow_run_id=workflow_run_id,
                exc_info=True,
            )

    async def get_or_create_for_script(
        self,
        script_id: str | None = None,
        browser_session_id: str | None = None,
        organization_id: str | None = None,
    ) -> BrowserState:
        context = skyvern_context.current()
        workflow_run_id = context.workflow_run_id if context else None
        browser_state = self.get_for_script(script_id=script_id)
        if browser_state:
            return await _on_browser_state_acquired(
                browser_state,
                workflow_run_id,
                live_run_ids=self._live_run_ids_sharing(browser_state),
                task_id=context.task_id if context else None,
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                manager=self,
            )

        if browser_session_id:
            # Fail closed: look the session up under its real organization_id (release's symmetric key).
            if not organization_id:
                raise MissingOrganizationForBrowserSession(browser_session_id)
            if not script_id:
                raise MissingBrowserStateForBrowserSession(browser_session_id)
            async with self.acquiring_session_runnable(script_id):
                raw_generation_id = await app.PERSISTENT_SESSIONS_MANAGER.begin_session(
                    browser_session_id=browser_session_id,
                    runnable_type="script",
                    runnable_id=script_id,
                    organization_id=organization_id,
                )
                expected_runnable_generation_id = raw_generation_id if isinstance(raw_generation_id, str) else None
                if context is not None:
                    context.browser_session_runnable_id = script_id
                    context.browser_session_runnable_generation_id = expected_runnable_generation_id
                download_run_id = (
                    resolve_run_download_id(skyvern_context.current(), fallback_run_id=script_id) or script_id
                )
                LOG.info(
                    "Getting browser state for script",
                    browser_session_id=browser_session_id,
                )
                generation_kwargs: _BrowserStateGenerationKwargs = {}
                if expected_runnable_generation_id is not None:
                    generation_kwargs["expected_runnable_generation_id"] = expected_runnable_generation_id
                browser_state = await app.PERSISTENT_SESSIONS_MANAGER.get_browser_state(
                    browser_session_id,
                    organization_id=organization_id,
                    acquire=True,
                    expected_runnable_id=script_id,
                    download_run_id=download_run_id,
                    task_id=context.task_id if context else None,
                    workflow_run_id=workflow_run_id,
                    url=None,
                    workflow_permanent_id=context.workflow_permanent_id if context else None,
                    **generation_kwargs,
                )
                if browser_state is None:
                    # Fail closed: a cold/evicted session has no reusable state. Silently creating a local
                    # browser below would produce an unregistered state that terminal cleanup misclassifies as
                    # a reusable persistent session (keyed off browser_session_id) and leaks instead of closes.
                    raise MissingBrowserStateForBrowserSession(browser_session_id)
                self._store_session_lease(
                    script_id,
                    _PersistentSessionLease(
                        session_id=browser_session_id,
                        organization_id=organization_id,
                        runnable_id=script_id,
                        runnable_generation_id=expected_runnable_generation_id,
                        browser_state=browser_state,
                    ),
                )
            page = await browser_state.get_working_page()
            if not page:
                LOG.warning("Browser state has no page to run the script", script_id=script_id)
        proxy_location = ProxyLocation.RESIDENTIAL
        if not browser_state:
            browser_state = await self._create_browser_state(
                proxy_location=proxy_location,
                script_id=script_id,
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                workflow_permanent_id=context.workflow_permanent_id if context else None,
            )

        if self.is_local_browser_state_retired(browser_state):
            raise MissingBrowserState("Local browser driver is retiring")
        if script_id:
            self.pages[script_id] = browser_state
        await browser_state.get_or_create_page(
            proxy_location=proxy_location,
            task_id=context.task_id if context else None,
            workflow_run_id=workflow_run_id,
            workflow_permanent_id=context.workflow_permanent_id if context else None,
            script_id=script_id,
            organization_id=organization_id,
            browser_session_id=browser_session_id,
        )

        return await _on_browser_state_acquired(
            browser_state,
            workflow_run_id,
            live_run_ids=self._live_run_ids_sharing(browser_state),
            task_id=context.task_id if context else None,
            organization_id=organization_id,
            browser_session_id=browser_session_id,
            manager=self,
        )

    async def cleanup_for_script(
        self,
        script_id: str,
        close_browser_on_completion: bool = True,
        browser_session_id: str | None = None,
        organization_id: str | None = None,
    ) -> BrowserState | None:
        """Terminal reclamation of a standalone script's browser resources, mirroring
        ``cleanup_for_task``. Drops the run's pinned engine owner and the script-keyed page together
        so a completed script leaves no page, engine selection, or coordination entry behind. Called
        once at the script run's terminal boundary — never on a transient page/resource close, so a
        script that reconnects/reuses its state within a run keeps it. A state backing a persistent
        browser session is released (not driver-closed) so the session can be reused; its driver
        closes with the session. Errors are logged, not raised.
        """
        LOG.info("Cleaning up for script", script_id=script_id)
        session_lease = self._persistent_session_leases.get(script_id)
        pending_cancel: asyncio.CancelledError | None = None
        try:
            await self._drop_engine_owner(script_id)
        except asyncio.CancelledError as exc:
            # Our own cancellation surfaced while awaiting the owner's termination. Still reclaim the page and
            # session below — a cancelled terminal run must not leak them — then re-raise so the caller's
            # cancellation stays native. Only this first await parks on an in-flight resolver; the remaining
            # cleanup awaits run to completion because the delivered cancellation was already consumed here.
            pending_cancel = exc
        except Exception:
            # Contain an ordinary owner-drop failure so page/trace/close/release cleanup below is still
            # attempted.
            LOG.warning("Failed to drop engine owner during script cleanup", script_id=script_id, exc_info=True)

        async def _reclaim() -> BrowserState | None:
            # A session-backed script is released, not closed, so its browser stays mapped for reuse. Both the
            # close and the recorder sweep gate on this, or the sweep would free the display flock under it.
            effective_close = close_browser_on_completion and not browser_session_id
            browser_state_to_close = self.pages.pop(script_id, None)
            if browser_state_to_close:
                browser_state_to_close.mark_run_released()
                if browser_state_to_close.browser_context and browser_state_to_close.browser_artifacts.traces_dir:
                    trace_path = f"{browser_state_to_close.browser_artifacts.traces_dir}/{script_id}.zip"
                    try:
                        await browser_state_to_close.browser_context.tracing.stop(path=trace_path)
                        LOG.info("Stopped tracing", trace_path=trace_path)
                    except Exception:
                        LOG.warning("Failed to stop tracing during script cleanup", script_id=script_id, exc_info=True)
                try:
                    await browser_state_to_close.close(
                        close_browser_on_completion=effective_close,
                        release_driver=False if browser_session_id else None,
                    )
                except Exception:
                    LOG.warning("Failed to close script browser state", script_id=script_id, exc_info=True)
            if browser_session_id and organization_id:
                # Best-effort per the "errors are logged, not raised" contract: a release failure must not
                # escape cleanup and mask the script's own exception (this runs in run_script's finally).
                try:
                    await self._release_persistent_session(
                        browser_session_id,
                        organization_id,
                        session_lease,
                        script_id,
                    )
                    LOG.info("Released browser session", browser_session_id=browser_session_id)
                except Exception:
                    LOG.warning(
                        "Failed to release browser session during script cleanup",
                        script_id=script_id,
                        browser_session_id=browser_session_id,
                        exc_info=True,
                    )
                finally:
                    # This is the script's only cleanup call, so a retained lease is never retried —
                    # it just reads as "still running" to the reaper's lease gate and pins the
                    # session. Drop it either way and leave the occupied row to the reaper.
                    self._discard_session_lease(script_id, session_lease)
            elif browser_session_id:
                LOG.warning("Organization ID not specified, cannot release browser session", script_id=script_id)
            # Whole-display recorder orphan sweep (shielded so a cancel cannot skip it and leak). Gated on
            # EFFECTIVE close — a keep-open or session-backed script keeps its live recorder. The local MP4 is
            # left under VIDEO_PATH; the terminal upload reads it after this returns, so unlinking here truncates.
            if effective_close:
                await stop_display_recorders_for_owner(script_id)
            return browser_state_to_close

        # Shield the page/trace/close/release reclamation as one unit: a caller cancellation (shutdown or
        # timeout) arriving mid-trace/close/release must not skip the rest and leak, so let it finish, then
        # re-raise so the caller's cancellation stays native. (_drop_engine_owner above keeps its own
        # cancellation handling — it must not block on a suppressing resolver.)
        reclaim = asyncio.ensure_future(_reclaim())
        try:
            browser_state_to_close = await asyncio.shield(reclaim)
        except asyncio.CancelledError as exc:
            pending_cancel = pending_cancel or exc
            # Keep shielding across further cancellations while draining: a second cancel (e.g. a shutdown
            # re-cancel) must not cancel the reclamation and recreate the leak. Preserve the FIRST
            # cancellation for the native re-raise.
            while not reclaim.done():
                try:
                    await asyncio.shield(reclaim)
                except asyncio.CancelledError:
                    pass
            browser_state_to_close = reclaim.result()
        if pending_cancel is not None:
            raise pending_cancel
        return browser_state_to_close

    def get_for_script(self, script_id: str | None = None) -> BrowserState | None:
        if script_id and script_id in self.pages:
            state = self.pages[script_id]
            return None if self.is_local_browser_state_retired(state) else state
        return None
