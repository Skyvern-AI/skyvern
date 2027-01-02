from __future__ import annotations

import asyncio
import inspect
import re
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from os import PathLike, fspath
from types import FrameType
from typing import Any, Literal, Protocol, TypeVar, cast, get_args, runtime_checkable
from urllib.parse import urldefrag

import pydantic
import structlog
from playwright.async_api import BrowserContext, ElementHandle, Frame, Locator, Page, Request, Response

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.core.skyvern_context import canonical_url, current
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.id import generate_action_id
from skyvern.forge.sdk.workflow.models.credential_release import CredentialReleaseGuard, written_value
from skyvern.schemas.steps import PageStillLoading
from skyvern.utils.url_validators import redacted_url_origin
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import ACTION_TYPE_TO_CLASS, Action, ActionStatus, SelectOption
from skyvern.webeye.actions.handler_utils import strategy_aware_input
from skyvern.webeye.browser_driver_errors import DRIVER_ERROR_TYPES, is_driver_error, is_driver_timeout_error
from skyvern.webeye.navigation import driver_nav_error_code, reported_nav_error_code
from skyvern.webeye.playwright_input import PlaywrightInputDefaults
from skyvern.webeye.utils.page import (
    SECRET_VISUAL_MASK_KEEP_TEXT_SCRIPT,
    apply_secret_visual_mask_to_active_element,
    apply_secret_visual_mask_to_locator,
)

LOG = structlog.get_logger()


@runtime_checkable
class _FrameIdentified(Protocol):
    """Raw-CDP requests and frames expose their CDP frame id; Playwright's do not."""

    @property
    def frame_id(self) -> str | None: ...


_LOCATOR_STRATEGY_INPUT_OPTIONS = frozenset({"delay", "force", "no_wait_after", "text", "timeout", "value"})
_PAGE_STRATEGY_INPUT_OPTIONS = frozenset(
    {"delay", "force", "no_wait_after", "selector", "strict", "text", "timeout", "value"}
)


def _effective_playwright_timeout(defaults: PlaywrightInputDefaults, timeout: float | None) -> float:
    """Resolve one aggregate deadline while preserving explicit zero."""
    return defaults.timeout_ms if timeout is None else timeout


def _page_strategy_input_locator(
    page: Page,
    selector: str,
    strict: bool | None,
    defaults: PlaywrightInputDefaults,
) -> Locator:
    """Build the locator equivalent of Page.fill/type without changing context strictness."""
    locator = page.locator(selector)
    if strict is not None:
        return locator if strict else locator.first
    return locator if defaults.strict_selectors else locator.first


CODE_BLOCK_FILENAME = "<code_block>"
# full_code = "\nasync def wrapper(...):\n<user code from line 3>"; user line = frame line - 2
CODE_LINE_OFFSET = 2
MAX_RECORDED_ACTION_VALIDATION_ERROR_FIELDS = 20
# Parameter redaction withholds a whole recorded action once its text passes 64 Ki characters. A script is recorded twice, as
# js_code and in the description, so two of these must fit with room for the rest.
RECORDED_TEXT_MAX_CHARS = 24 * 1024
RECORDED_DESCRIPTION_MAX_CHARS = 300
PENDING_CALL_DELAY_SECONDS = 20.0
MAX_STILL_LOADING_REQUESTS = 5
# Shared by persistence and Copilot projection. The measured attribute-heavy click fixture's
# first cause line ends at character 933, so 1000 retains it without forwarding the 8000-character
# capture budget into storage, the run UI, or model context.
RECORDED_FAILURE_RESPONSE_MAX_CHARS = 1000
RECORDED_FAILURE_CAPTURE_MAX_CHARS = 8000

# Kept in the OSS workflow runtime because the standalone CodeBlock runner image
# ships only `codeblock/`; its matching worker copy lives in failure_page_state.py.
COVERING_ELEMENT_SCRIPT = """el => {
  if (!(el instanceof Element)) return null;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return null;
  const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
  const doc = el.ownerDocument;
  if (x < 0 || y < 0 || x >= doc.documentElement.clientWidth || y >= doc.documentElement.clientHeight) return null;
  const hit = doc.elementFromPoint(x, y);
  if (!hit || hit === el || el.contains(hit)) return null;
  return '<' + hit.tagName.toLowerCase() + (hit.id ? ' id=' + JSON.stringify(hit.id) : '') + (hit.getAttribute('class') ? ' class=' + JSON.stringify(hit.getAttribute('class')) : '') + '>';
}"""

# A sign-in form is exactly one visible password field not marked new-password; sign-up and change-password forms
# show two or mark one new-password, and a one-time-code field alone also appears on payment confirmations.
# ponytail: main frame only, and an email-first sign-in page (password on the next page) is not detected.
SIGN_IN_FORM_SCRIPT = """() => {
  const visible = el => {
    if (el.disabled) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    return typeof el.checkVisibility === 'function' ? el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) : true;
  };
  const tokens = el => (el.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
  const passwords = [...document.querySelectorAll('input[type="password" i]')].filter(visible);
  return passwords.length === 1 && !tokens(passwords[0]).includes('new-password');
}"""


async def page_shows_sign_in_form(page: Page | None) -> bool:
    if page is None:
        return False
    try:
        async with asyncio.timeout(0.5):
            return await page.evaluate(SIGN_IN_FORM_SCRIPT) is True
    except Exception:  # noqa: BLE001 - failure evidence is best effort.
        return False


def append_failure_page_state(
    reason: str,
    *,
    final_url: str | None = None,
    page_title: str | None = None,
    covering_element: str | None = None,
    receiver_url: str | None = None,
) -> str:
    """Append already-masked facts. Callers must redact before this bounded projection."""
    facts = [
        ("Final URL", final_url),
        ("Page title", page_title),
        ("Covering element", covering_element),
        ("Failed on opened page", receiver_url),
    ]
    return reason + "".join(f"\n{label}: {value[:1000]}" for label, value in facts if value)


_PAGE_ACTION_MAP: dict[str, ActionType] = {
    "goto": ActionType.GOTO_URL,
    "go_back": ActionType.GO_BACK,
    "go_forward": ActionType.GO_FORWARD,
    "reload": ActionType.RELOAD_PAGE,
    "evaluate": ActionType.EXECUTE_JS,
}
# Effects a code block has on a tab other than its own. Those pages are raw Playwright objects
# below this proxy, so the broker hands the call back here to keep them on the action timeline.
_LISTED_PAGE_ACTION_MAP: dict[str, ActionType] = {
    "close": ActionType.CLOSE_PAGE,
    "bring_to_front": ActionType.SWITCH_TAB,
}
_LOCATOR_ACTION_MAP: dict[str, ActionType] = {
    "click": ActionType.CLICK,
    "dblclick": ActionType.CLICK,
    "fill": ActionType.INPUT_TEXT,
    "type": ActionType.INPUT_TEXT,
    "press_sequentially": ActionType.INPUT_TEXT,
    "press": ActionType.KEYPRESS,
    "select_option": ActionType.SELECT_OPTION,
    "check": ActionType.CHECKBOX,
    "uncheck": ActionType.CHECKBOX,
    "hover": ActionType.HOVER,
    "drag_to": ActionType.DRAG,
    "set_input_files": ActionType.UPLOAD_FILE,
}
# Sync locator factories on both Page and Locator; their results must stay wrapped.
_LOCATOR_FACTORY_METHODS = frozenset(
    {
        "get_by_role",
        "get_by_text",
        "get_by_label",
        "get_by_placeholder",
        "get_by_alt_text",
        "get_by_title",
        "get_by_test_id",
        "filter",
    }
)
_RECORDABLE_HANDLE_TYPE_NAMES = frozenset({"ElementHandle", "FrameLocator", "Locator"})
_HANDLE_RETURNING_METHODS = frozenset({"query_selector", "query_selector_all", "wait_for_selector"})
# SkyvernPage high-level API (page.extract / page.complete / ...). These are not raw
# Playwright calls, so they fall through the maps above and used to execute unrecorded —
# a navigate+extract block then rendered as only repeated "Goto URL" on the timeline.
# Mirror skyvern_page.py's @action_wrap table and the editor deriver
# (code_block_steps._METHOD_ACTION_TYPES) so extraction and the rest of the surface
# record as distinct, reader-facing steps.
# `extract` is absent on purpose: code blocks run on a raw Playwright page and must not reach
# the LLM extraction path, so nothing may author or record a page.extract call.
_HIGH_LEVEL_ACTION_MAP: dict[str, ActionType] = {
    "complete": ActionType.COMPLETE,
    "terminate": ActionType.TERMINATE,
    "wait": ActionType.WAIT,
    "reload_page": ActionType.RELOAD_PAGE,
    "scroll": ActionType.SCROLL,
    "keypress": ActionType.KEYPRESS,
    "move": ActionType.MOVE,
    "drag": ActionType.DRAG,
    "left_mouse": ActionType.LEFT_MOUSE,
    "download_file": ActionType.DOWNLOAD_FILE,
    "solve_captcha": ActionType.SOLVE_CAPTCHA,
    "verification_code": ActionType.VERIFICATION_CODE,
    "upload_file": ActionType.UPLOAD_FILE,
    "fill_autocomplete": ActionType.INPUT_TEXT,
}
# High-level methods whose natural-language `prompt` (positional or keyword) is the
# reader-facing description; mirrors code_block_steps._PROMPT_POSITIONAL_METHODS.
# reload/go_back/go_forward navigate without naming a destination, and their failures carry driver
# codes just as a goto's do.
_NAVIGATION_ACTION_TYPES = frozenset(
    {ActionType.GOTO_URL, ActionType.GO_BACK, ActionType.GO_FORWARD, ActionType.RELOAD_PAGE}
)


_PROMPT_METHODS: frozenset[str] = frozenset({"complete", "solve_captcha", "verification_code"})

OnAction = Callable[[Action], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PendingAction:
    call_name: str
    threshold_seconds: float
    code_line: int | None = None
    action_type: ActionType | None = None
    action_order: int | None = None


OnPendingAction = Callable[[PendingAction], None]

# Spelled out again where this module cannot be imported; both spellings must stay equal.
DOCUMENT_FAILURE_ATTRIBUTE = "_skyvern_document_failure"
FAILURE_PAGE_ATTRIBUTE = "_skyvern_failure_page"
DocumentFailureRelation = Literal["associated", "context"]
_ABORTED_NAVIGATION_CODE = "net::ERR_ABORTED"


@dataclass(frozen=True, slots=True)
class DocumentFailureReceipt:
    """``associated``: the failed document opened after the failing call began, or during the call before it when
    the failing call is the latest one. ``context``: an older failure nothing superseded, never claimed as the cause."""

    attempt_id: int
    origin: str | None
    driver_code: str | None
    response_status: int | None
    relation: DocumentFailureRelation


NAVIGATION_OBSERVATION_ATTRIBUTE = "_skyvern_navigation_observation"
NavigationWaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle"]
_NAVIGATION_WAIT_STATES: frozenset[str] = frozenset(get_args(NavigationWaitUntil))


@dataclass(frozen=True, slots=True)
class NavigationObservation:
    """What the browser reported for a failed goto's own document; milestones are ms from the goto's start and
    None means the browser did not report it."""

    attempt_id: int | None
    requested_wait_until: NavigationWaitUntil | None
    response_status: int | None
    commit_ms: int | None
    domcontentloaded_ms: int | None
    load_ms: int | None
    elapsed_ms: int
    superseded: bool | None


TIMED_OUT_CALL_ATTRIBUTE = "_skyvern_timed_out_call"
VISIBILITY_WAIT_EXAMINED_MATCHES = 5
VISIBILITY_WAIT_OBSERVATION_SECONDS = 1.0
VisibilityWaitStatus = Literal["observed", "truncated", "unavailable"]


@dataclass(frozen=True, slots=True)
class VisibilityWaitObservation:
    """What a timed-out visibility wait's locator matched just after the timeout. ``truncated`` means it matched more
    elements than were examined; ``unavailable`` carries no values."""

    status: VisibilityWaitStatus
    match_count: int | None = None
    selected_visible: bool | None = None
    examined_count: int | None = None
    visible_count: int | None = None


_VISIBILITY_WAIT_UNAVAILABLE = VisibilityWaitObservation(status="unavailable")

FILL_TIMEOUT_OBSERVATION_SECONDS = 1.0
# Includes the up to half a second the secure runner spends on its own failure reads before the block sees the error.
FILL_TIMEOUT_BLOCK_DELAY_SECONDS = 1.0
FillTimeoutStatus = Literal["observed", "truncated", "unavailable"]


@dataclass(frozen=True, slots=True)
class FillTimeoutObservation:
    """What a timed-out ``locator.fill`` matched just after the timeout. ``truncated`` means the driver cannot say
    whether the selected match is editable; ``unavailable`` carries no values."""

    status: FillTimeoutStatus
    match_count: int | None = None
    selected_visible: bool | None = None
    selected_enabled: bool | None = None
    selected_editable: bool | None = None


_FILL_TIMEOUT_UNAVAILABLE = FillTimeoutObservation(status="unavailable")


@dataclass(frozen=True, slots=True)
class _MatchSet:
    """What a call looked at: ``picked``, chosen from ``matches`` by ``index``. A call that needs a single match picks
    none, so ``picked`` is ``matches`` and ``index`` is None."""

    picked: Locator
    matches: Locator
    index: int | None

    def selected_position(self, total: int) -> int | None:
        if self.index is None:
            return 0 if total == 1 else None
        position = self.index if self.index >= 0 else total + self.index
        return position if 0 <= position < total else None


@dataclass(frozen=True, slots=True)
class _TimedOutCall:
    match_set: _MatchSet | None
    page: Page | None
    activity: int
    commit_count: int | None
    recorder: _Recorder

    def document_unchanged(self) -> bool:
        return self.commit_count is not None and self.recorder.frame_commits.get(id(self.page)) == self.commit_count


class _VisibilityWait(_TimedOutCall):
    __slots__ = ()


class _FillTimeout(_TimedOutCall):
    __slots__ = ()


_TimedOutCallT = TypeVar("_TimedOutCallT", bound=_TimedOutCall)
_ReadT = TypeVar("_ReadT")


@dataclass(slots=True)
class _DocumentAttempt:
    attempt_id: int
    opened_generation: int
    request: Request
    origin: str | None
    response_status: int | None = None
    failed: bool = False
    driver_code: str | None = None
    committed_at: float | None = None
    dcl_at: float | None = None
    load_at: float | None = None
    aborted: bool = False


@dataclass(slots=True, eq=False)
class _NavigationSlot:
    started: float
    target: str | None
    attempt: _DocumentAttempt | None = None


def _without_fragment(url: str) -> str:
    return urldefrag(url).url


def _document_identity(url: str) -> str:
    return canonical_url(_without_fragment(url))


def _elapsed_ms(started: float, at: float | None) -> int | None:
    return None if at is None else int((at - started) * 1000)


def _stamp_navigation_observation(exc: BaseException, observation: NavigationObservation) -> None:
    with suppress(Exception):
        BaseException.__getattribute__(exc, "__dict__")[NAVIGATION_OBSERVATION_ATTRIBUTE] = observation


def navigation_observation_from_exception(exc: BaseException) -> NavigationObservation | None:
    try:
        stamped = BaseException.__getattribute__(exc, "__dict__").get(NAVIGATION_OBSERVATION_ATTRIBUTE)
    except Exception:
        return None
    return stamped if isinstance(stamped, NavigationObservation) else None


# However block code picks one match (``.first``, ``.last``, ``.nth(n)``, ``.all()``), the driver's own selector ends in
# this part. An index in any other form than a short whole number is left to the driver and matches without a group.
_PICK = re.compile(r"\s*\*?nth\s*=(?:\s*(-?[0-9]{1,9})\s*$)?")


def _locator_match_set(locator: Locator) -> _MatchSet | None:
    """None when the selector does not show what ``locator`` was picked from."""
    selector = locator._impl_obj._selector
    matches, _, last_part = selector.rpartition(">>")
    pick = _PICK.match(last_part)
    # A label from ``.describe()`` follows the pick and can hold any text.
    if "internal:describe=" in selector or (pick is not None and (pick[1] is None or not matches.strip())):
        return None
    if pick is None:
        return _MatchSet(locator, locator, None)
    return _MatchSet(locator, locator.page.locator(matches), int(pick[1]))


def _selector_wait_match_set(
    page: Page, recorder: _Recorder, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> _MatchSet | None:
    locator = page.locator(kwargs.get("selector", _arg(args, 0)))
    match_set = _locator_match_set(locator)
    strict = kwargs.get("strict")
    if strict is None:
        strict = recorder.playwright_input_defaults.strict_selectors
    return (
        match_set
        if strict or match_set is None or match_set.index is not None
        else _MatchSet(locator.first, locator, 0)
    )


def _waits_until_visible(kwargs: dict[str, Any]) -> bool:
    return kwargs.get("state") in (None, "visible")


def _stamp_timed_out_call(
    exc: BaseException,
    kind: type[_TimedOutCall],
    recorder: _Recorder,
    page: Page | None,
    match_set: Callable[[], _MatchSet | None],
    activity: int,
) -> None:
    with suppress(Exception):
        if is_driver_timeout_error(exc):
            BaseException.__getattribute__(exc, "__dict__")[TIMED_OUT_CALL_ATTRIBUTE] = kind(
                match_set=match_set(),
                page=page,
                activity=activity,
                commit_count=recorder.frame_commits.get(id(page)),
                recorder=recorder,
            )


def _stamped_timed_out_call(exc: BaseException, kind: type[_TimedOutCallT]) -> _TimedOutCallT | None:
    try:
        stamped = BaseException.__getattribute__(exc, "__dict__").get(TIMED_OUT_CALL_ATTRIBUTE)
    except Exception:
        return None
    return stamped if isinstance(stamped, kind) else None


def visibility_wait_superseded(exc: BaseException) -> bool:
    """Whether the block made another call, or could have made one unseen, after the wait that raised ``exc``."""
    wait = _stamped_timed_out_call(exc, _VisibilityWait)
    return wait is not None and wait.activity != wait.recorder.activity


def fill_timeout_superseded(exc: BaseException) -> bool:
    """Whether the block made another call after the fill that raised ``exc``, still has one running, or waited."""
    fill = _stamped_timed_out_call(exc, _FillTimeout)
    return fill is not None and (
        fill.activity != fill.recorder.activity or fill.recorder.open_calls > 0 or block_waited_after_fill_timeout(exc)
    )


def block_waited_after_fill_timeout(exc: BaseException) -> bool:
    fill = _stamped_timed_out_call(exc, _FillTimeout)
    return fill is not None and (
        time.monotonic() - fill.recorder.last_call_returned_at > FILL_TIMEOUT_BLOCK_DELAY_SECONDS
    )


async def observe_visibility_wait(exc: BaseException, *, superseded: bool) -> VisibilityWaitObservation | None:
    """Read the matches of the timed-out visibility wait that raised ``exc``; None when no such wait did."""
    wait = _stamped_timed_out_call(exc, _VisibilityWait)
    if wait is None:
        return None
    if superseded:
        return _VISIBILITY_WAIT_UNAVAILABLE
    observation = await _read_within(_read_visibility_wait(wait), VISIBILITY_WAIT_OBSERVATION_SECONDS)
    return observation or _VISIBILITY_WAIT_UNAVAILABLE


async def observe_fill_timeout(exc: BaseException, *, superseded: bool) -> FillTimeoutObservation | None:
    """Read what the timed-out ``locator.fill`` that raised ``exc`` matches; None when no such fill did."""
    fill = _stamped_timed_out_call(exc, _FillTimeout)
    if fill is None:
        return None
    if superseded:
        return _FILL_TIMEOUT_UNAVAILABLE
    observation = await _read_within(_settled_sample(fill, _sample_fill_target), FILL_TIMEOUT_OBSERVATION_SECONDS)
    return observation or _FILL_TIMEOUT_UNAVAILABLE


async def _read_within(reads: Coroutine[Any, Any, _ReadT], seconds: float) -> _ReadT | None:
    """None when ``reads`` failed or did not end in time."""
    task = asyncio.ensure_future(reads)
    try:
        await asyncio.wait({task}, timeout=seconds)
        if not task.done() or task.cancelled() or task.exception() is not None:
            return None
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            # Retrieves a late driver error, which asyncio would otherwise log as never retrieved.
            task.add_done_callback(lambda late: late.cancelled() or late.exception())


async def _settled_sample(
    timed_out: _TimedOutCall, sample: Callable[[_MatchSet], Awaitable[_ReadT | None]]
) -> _ReadT | None:
    match_set = timed_out.match_set
    if match_set is None or not timed_out.document_unchanged():
        return None
    first = await sample(match_set)
    # The reads of one sample are separate driver calls, so a page that is still changing shows as two that differ.
    if first is None or await sample(match_set) != first or not timed_out.document_unchanged():
        return None
    return first


async def _read_visibility_wait(wait: _VisibilityWait) -> VisibilityWaitObservation:
    settled = await _settled_sample(wait, _sample_match_set)
    if settled is None:
        return _VISIBILITY_WAIT_UNAVAILABLE
    total, examined, selected_visible = settled
    return VisibilityWaitObservation(
        status="truncated" if total > len(examined) else "observed",
        match_count=total,
        selected_visible=selected_visible,
        examined_count=len(examined),
        visible_count=sum(examined),
    )


async def _count_matches(matches: Locator, budget_seconds: float) -> int | None:
    started = time.monotonic()
    async with asyncio.TaskGroup() as reads:
        count = reads.create_task(matches.count())
        if ">> internal:control=enter-frame" in matches._impl_obj._selector:
            # count() looks in the first matching frame only. This refuses several, as the timed-out call does.
            reads.create_task(matches.first.is_visible())
    # A count this slow leaves no time for the remaining reads, and the page would keep working on reads nobody
    # waits for.
    return None if time.monotonic() - started > budget_seconds / 4 else count.result()


async def _sample_match_set(match_set: _MatchSet) -> tuple[int, list[bool], bool | None] | None:
    picked, matches, index = match_set.picked, match_set.matches, match_set.index
    total = await _count_matches(matches, VISIBILITY_WAIT_OBSERVATION_SECONDS)
    if total is None:
        return None
    position = match_set.selected_position(total)
    examined = min(total, VISIBILITY_WAIT_EXAMINED_MATCHES)
    async with asyncio.TaskGroup() as reads:
        picked_count = reads.create_task(picked.count()) if index is not None else None
        visible = [reads.create_task(matches.nth(place).is_visible()) for place in range(examined)]
        if position is not None and position >= examined:
            visible.append(reads.create_task(picked.is_visible()))
    # The driver is the authority on what the selector picks.
    if picked_count is not None and picked_count.result() != (position is not None):
        return None
    values = [read.result() for read in visible]
    return total, values[:examined], None if position is None else values[min(position, examined)]


async def _sample_fill_target(match_set: _MatchSet) -> FillTimeoutObservation | None:
    total = await _count_matches(match_set.matches, FILL_TIMEOUT_OBSERVATION_SECONDS)
    if total is None:
        return None
    selected = match_set.selected_position(total) is not None
    if match_set.index is None and not selected:
        return FillTimeoutObservation(status="observed", match_count=total)
    # One element for all three states, so a page that swaps the field cannot mix two of them. The singular
    # element_handle() would first run the locator handlers the block registered, which can act on the page.
    handles = await match_set.picked.element_handles()
    try:
        # The driver is the authority on what the selector picks.
        if len(handles) != selected:
            return None
        return await _fill_target_states(handles[0], total) if handles else FillTimeoutObservation("observed", total)
    finally:
        await _dispose(handles)


async def _fill_target_states(handle: ElementHandle, total: int) -> FillTimeoutObservation | None:
    async with asyncio.TaskGroup() as reads:
        visible = reads.create_task(handle.is_visible())
        enabled = reads.create_task(handle.is_enabled())
        editable = reads.create_task(_editable_unless_refused(handle))
    # A disabled element is never editable, so the page changed between the two reads.
    if editable.result() and not enabled.result():
        return None
    return FillTimeoutObservation(
        status="truncated" if editable.result() is None else "observed",
        match_count=total,
        selected_visible=visible.result(),
        selected_enabled=enabled.result(),
        selected_editable=editable.result(),
    )


async def _editable_unless_refused(handle: ElementHandle) -> bool | None:
    """None when the driver answers for ``handle`` but not whether it is editable, as for a button."""
    try:
        return await handle.is_editable()
    except Exception as exc:
        if not is_driver_error(exc) or is_driver_timeout_error(exc):
            raise
        # Raises for an element that has left the page, which is_editable() refuses with the same error type.
        await handle.is_enabled()
        return None


async def _dispose(handles: Sequence[ElementHandle]) -> None:
    for handle in handles:
        with suppress(Exception):
            await handle.dispose()


def _stamp_document_failure(exc: BaseException, receipt: DocumentFailureReceipt | None) -> None:
    """A None stamp still marks ``exc`` as a recorded failure, so it never borrows a sibling's receipt."""
    with suppress(Exception):
        stamps = BaseException.__getattribute__(exc, "__dict__")
        if receipt is not None:
            stamps[DOCUMENT_FAILURE_ATTRIBUTE] = receipt
        else:
            stamps.setdefault(DOCUMENT_FAILURE_ATTRIBUTE, None)


def _stamp_failure_page(exc: BaseException, locator: Locator | None, page: Page | None) -> None:
    """The latest recorded call to raise ``exc`` names its page, whatever ran concurrently since."""
    with suppress(Exception):
        if locator is not None:
            # An element handle has no page; its call keeps the page it was given.
            with suppress(AttributeError):
                page = locator.page
        if page is not None:
            BaseException.__getattribute__(exc, "__dict__")[FAILURE_PAGE_ATTRIBUTE] = page


def _stamped_failure_page(exc: BaseException) -> Page | None:
    try:
        return BaseException.__getattribute__(exc, "__dict__").get(FAILURE_PAGE_ATTRIBUTE)
    except Exception:
        return None


def _document_origin(url: str) -> str | None:
    origin = redacted_url_origin(url)
    return None if origin == "<redacted>" else origin


def _frame_user_line() -> int | None:
    # Walk f_back instead of inspect.stack(), which reads source for every frame; this runs on
    # every recorded action, on the await chain that counts against the code block timeout.
    frame: FrameType | None = sys._getframe()
    while frame is not None:
        if frame.f_code.co_filename == CODE_BLOCK_FILENAME:
            return max(frame.f_lineno - CODE_LINE_OFFSET, 1)
        frame = frame.f_back
    return None


def user_code_line_from_exception(exc: BaseException) -> int | None:
    try:
        tb = BaseException.__getattribute__(exc, "__traceback__")
        line: int | None = None
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == CODE_BLOCK_FILENAME:
                line = max(tb.tb_lineno - CODE_LINE_OFFSET, 1)
            tb = tb.tb_next
        return line
    except BaseException:
        return None


def _recorded_text(text: str) -> str:
    """Longer text is left out whole: a cut could split a secret, and masking would then miss it."""
    return text if len(text) <= RECORDED_TEXT_MAX_CHARS else f"({len(text)} characters, not recorded)"


def _describe(name: str, target: str | None, args: tuple[Any, ...]) -> str:
    arg = next((str(a) for a in args if isinstance(a, (str, int, float))), None)
    parts = [name]
    if target:
        parts.append(target)
    if arg is not None and arg != target:
        parts.append(_recorded_text(arg))
    return " ".join(parts)


def _factory_selector(name: str, args: tuple[Any, ...]) -> str:
    arg = next((str(a) for a in args if isinstance(a, (str, int, float))), None)
    return f"{name}({arg})" if arg is not None else name


_SENDING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class CallEffect:
    """What a call's page did before its next call, or until now: the requests it sent that can change something on a
    site, and the address it went to. ``started_at`` is the page's address just before the call."""

    sent: tuple[Request, ...] = ()
    moved_to: str | None = None
    started_at: str = ""


@dataclass
class _CallStart:
    action_id: str
    page: Page
    address: str
    sent: list[Request] = field(default_factory=list)


def _page_address(page: Page) -> str:
    with suppress(Exception):
        return page.url
    return ""


def is_element_handle(value: Any) -> bool:
    return type(value).__name__ == "ElementHandle"


def _string_value(value: Any) -> str | None:
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, PathLike):
        return fspath(value)
    return None


def _arg(args: tuple[Any, ...], index: int) -> Any:
    return args[index] if len(args) > index else None


def _page_value_index(name: str, target: str | None) -> int:
    # Direct Playwright page web actions take selector first, value second.
    return 1 if target is None and name.startswith("page.") else 0


def _element_id(name: str, target: str | None, args: tuple[Any, ...]) -> str:
    return target or (_string_value(_arg(args, 0)) if name.startswith("page.") else None) or ""


def _select_option(value: Any, kwargs: dict[str, Any]) -> SelectOption | None:
    if value is None:
        if not {"label", "value", "index"} & kwargs.keys():
            return None
        value = {key: kwargs.get(key) for key in ("label", "value", "index")}
    if isinstance(value, str):
        return SelectOption(value=value)
    if isinstance(value, int):
        return SelectOption(index=value)
    if isinstance(value, dict):
        return SelectOption(
            label=_string_value(value.get("label")),
            value=_string_value(value.get("value")),
            index=value.get("index") if isinstance(value.get("index"), int) else None,
        )
    return None


def _recorded_action_fields(
    action_type: ActionType,
    name: str,
    target: str | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if action_type.is_web_action():
        fields["element_id"] = _element_id(name, target, args)

    value_index = _page_value_index(name, target)
    if action_type == ActionType.GOTO_URL:
        fields["url"] = _string_value(kwargs.get("url", _arg(args, 0)))
    elif action_type == ActionType.INPUT_TEXT:
        # Preserve the existing recorder privacy boundary: input values may be credentials,
        # so the typed action carries the required field without retaining the raw value.
        fields["text"] = ""
    elif action_type == ActionType.UPLOAD_FILE:
        file_value = kwargs.get("file_url", _arg(args, value_index))
        if isinstance(file_value, dict):
            # An in-memory payload ({name, mimeType, buffer}): record the name, never the bytes.
            file_value = file_value.get("name")
        fields["file_url"] = _string_value(file_value)
    elif action_type == ActionType.DOWNLOAD_FILE:
        fields["file_name"] = _string_value(kwargs.get("file_name", _arg(args, 0))) or "download_file"
        download_url = _string_value(kwargs.get("download_url", _arg(args, 1)))
        if download_url is not None:
            fields["download_url"] = download_url
    elif action_type in (ActionType.SWITCH_TAB, ActionType.CLOSE_PAGE):
        # Required on SwitchTabAction, so without it the typed action degrades to a base Action.
        tab_index = kwargs.get("tab_index")
        if isinstance(tab_index, int):
            fields["tab_index"] = tab_index
    elif action_type == ActionType.SELECT_OPTION:
        option = _select_option(kwargs.get("value", _arg(args, value_index)), kwargs)
        if option is not None:
            fields["option"] = option
    elif action_type == ActionType.CHECKBOX:
        fields["is_checked"] = not name.endswith(".uncheck")
    elif action_type == ActionType.EXTRACT:
        prompt = kwargs.get("prompt", _arg(args, 0))
        if isinstance(prompt, str):
            fields["data_extraction_goal"] = prompt
        schema = kwargs.get("schema", _arg(args, 1))
        if schema is not None:
            fields["data_extraction_schema"] = schema
    elif action_type == ActionType.EXECUTE_JS:
        script = _string_value(kwargs.get("expression", _arg(args, 0)))
        fields["js_code"] = None if script is None else _recorded_text(script)
    elif action_type == ActionType.KEYPRESS:
        keys = kwargs.get("keys", _arg(args, 0))
        fields["keys"] = (
            [str(key) for key in keys] if isinstance(keys, list) else [str(keys)] if keys is not None else []
        )
        fields["hold"] = bool(kwargs.get("hold", False))
        if "duration" in kwargs:
            fields["duration"] = int(kwargs["duration"])
    elif action_type == ActionType.SCROLL:
        fields["scroll_x"] = kwargs.get("scroll_x", _arg(args, 0))
        fields["scroll_y"] = kwargs.get("scroll_y", _arg(args, 1))
    elif action_type == ActionType.MOVE:
        fields["x"] = kwargs.get("x", _arg(args, 0))
        fields["y"] = kwargs.get("y", _arg(args, 1))
    elif action_type == ActionType.DRAG:
        if not name.endswith(".drag_to"):
            fields["start_x"] = kwargs.get("start_x", _arg(args, 0))
            fields["start_y"] = kwargs.get("start_y", _arg(args, 1))
            fields["path"] = kwargs.get("path", _arg(args, 2))
    elif action_type == ActionType.LEFT_MOUSE:
        fields["x"] = kwargs.get("x", _arg(args, 0))
        fields["y"] = kwargs.get("y", _arg(args, 1))
        fields["direction"] = kwargs.get("direction", _arg(args, 2))
    return {key: value for key, value in fields.items() if value is not None}


def recorded_action_class(action_type: str | None) -> type[Action]:
    return ACTION_TYPE_TO_CLASS.get(action_type, Action) if isinstance(action_type, str) else Action


def _action_from_fields(
    action_type: ActionType,
    fields: dict[str, Any],
    *,
    warning: str,
) -> Action:
    action_class = recorded_action_class(action_type)
    if action_class is Action:
        return Action(**fields)
    try:
        return action_class(**fields)
    except pydantic.ValidationError as exc:
        error_count = exc.error_count()
        error_fields = []
        # errors() materializes a dict per failure, so only call it when every entry fits. Retain
        # only loc/type because input/msg can echo the value that failed validation.
        if error_count <= MAX_RECORDED_ACTION_VALIDATION_ERROR_FIELDS:
            for error in exc.errors():
                field_path = ".".join(str(part) for part in error["loc"])
                error_fields.append((field_path, error["type"]))
        LOG.warning(
            warning,
            action_type=action_type,
            subclass=action_class.__name__,
            error_count=error_count,
            error_fields=error_fields,
            error_fields_truncated=error_count > MAX_RECORDED_ACTION_VALIDATION_ERROR_FIELDS,
        )
        return Action(**fields)


def recorded_action_from_payload(raw: dict[str, Any]) -> Action:
    action_type = ActionType(raw["action_type"])
    return _action_from_fields(
        action_type,
        raw,
        warning="Failed to instantiate masked recorded action subclass, falling back to base Action",
    )


async def _wait_for_field(target: Any, name: str, selector: str | None, kwargs: dict[str, Any]) -> None:
    """Wait for the field as the typing call would: a failure carries that call's name, and after a long wait the call
    gets only the rest of its timeout."""
    timeout, started = kwargs.get("timeout"), time.monotonic()
    try:
        if selector is None:
            await target.wait_for(state="attached", timeout=timeout)
        else:
            await target.wait_for_selector(selector, state="attached", timeout=timeout)
    except DRIVER_ERROR_TYPES as error:
        text = re.sub(r"^\w+\.\w+: ", f"{type(target).__name__}.{name.partition('.')[2]}: ", str(error))
        error.args, vars(error)["_message"] = (text,), text
        raise
    waited = (time.monotonic() - started) * 1000
    if isinstance(timeout, int | float) and timeout > 0 and waited > 100:
        kwargs["timeout"] = max(1, round(timeout - waited))


async def _cover_typed_secret(target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    """Cover the field in the step's pictures and its recording, as the other steps do: for a card number, a CVV and a
    one-time code that a person typed in the app always, for any other secret of the run with Mask Secrets on."""
    value = written_value(name, args, kwargs)
    context = current()
    if not settings.ENABLE_SECRET_VISUAL_MASKING or not isinstance(value, str) or context is None:
        return
    manager = app.WORKFLOW_CONTEXT_MANAGER
    run_id = context.workflow_run_id
    always = manager.is_card_secret_text(run_id, value)
    if not always and not (
        manager.mask_secrets_enabled_for_run(run_id) and manager.is_typed_secret_value(run_id, value)
    ):
        return
    if name.startswith("keyboard."):
        await apply_secret_visual_mask_to_active_element(
            target, skip_password_input=not always, every_box=True, keep_text=True
        )
    elif is_element_handle(target):
        try:
            await target.evaluate(SECRET_VISUAL_MASK_KEEP_TEXT_SCRIPT)
        except Exception:
            LOG.warning("Failed to apply secret visual mask", exc_info=True)
    else:
        field, selector = target, None
        if name.startswith("page."):
            selector = kwargs.get("selector", _arg(args, 0))
            if not isinstance(selector, str):
                return  # The call names no field: the page object refuses it, or finds the field itself.
            field = target.locator(selector).first
        await _wait_for_field(target, name, selector, kwargs)
        await apply_secret_visual_mask_to_locator(
            field,
            timeout=kwargs.get("timeout"),
            skip_password_input=not always,
            every_box=True,
            keep_text=True,
        )


# How `written_value` names a call on an object of the driver that block code holds as it is. A frame names the field
# with a selector, as a page does.
_UNRECORDED_CALL_PREFIXES = {"ElementHandle": "locator", "Frame": "page", "Locator": "locator", "Page": "page"}


async def cover_unrecorded_typing(target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    """Cover the field before ``target.name(...)`` types, for a call that no recording proxy sees: on a child frame and
    what it hands out, for example."""
    if isinstance(target, RecordingFrame):
        target = target._skyvern_page_operation_argument()
    prefix = _UNRECORDED_CALL_PREFIXES.get(type(target).__name__)
    if prefix is not None:
        await _cover_typed_secret(target, f"{prefix}.{name}", args, kwargs)


class _Recorder:
    def __init__(
        self,
        on_action: OnAction | None = None,
        credential_release_guard: CredentialReleaseGuard | None = None,
        on_pending_action: OnPendingAction | None = None,
        strategy_aware_typing: bool = False,
        playwright_input_defaults: PlaywrightInputDefaults | None = None,
    ) -> None:
        self.actions: list[Action] = []
        self.last_exception: BaseException | None = None
        self.failed_locator: Locator | None = None
        self.failed_locator_exception: BaseException | None = None
        # The raw page a failed page or frame call ran on; a failed locator call names its page itself.
        self.failed_page: Page | None = None
        self.failed_nav_error_code: str | None = None
        self.failed_nav_error_code_exception: BaseException | None = None
        self.document_attempts: dict[int, _DocumentAttempt] = {}
        self.document_failure: tuple[BaseException, DocumentFailureReceipt] | None = None
        self.document_failure_generation = 0
        # Documents committed in any frame of a page; a page missing here cannot tell whether its document changed.
        self.frame_commits: dict[int, int] = {}
        self.main_frame_commits: dict[int, int] = {}
        self._document_attempt_count = 0
        self._document_listeners: list[tuple[Page, str, Callable[..., None]]] = []
        self._pending_document_binding: deque[tuple[BaseException, int, int, _DocumentAttempt]] = deque(maxlen=8)
        self._navigation_slots: dict[int, list[_NavigationSlot]] = {}
        self._committed_attempts: dict[int, _DocumentAttempt] = {}
        # One proxy per page of the run, shared by every wrapper: a page reached from a second tab
        # has to be the same object, or identity comparisons fail and the worker hands out a
        # second handle for the page it already registered.
        self.page_proxies: dict[int, tuple[Any, Any]] = {}
        self.claimed_popups: dict[int, Page] = {}
        self.failure_operation_generation = 0
        # Calls the block has started and ended, and unwrapped driver objects it has taken.
        self.activity = 0
        self.open_calls = 0
        # After the screenshot of the call, so only the block's own time counts from here.
        self.last_call_returned_at = 0.0
        self.page_still_loading: PageStillLoading | None = None
        self._next_action_order = 0
        self._call_starts: list[_CallStart] = []
        self._newest_calls: dict[int, _CallStart] = {}
        self._on_action = on_action
        self._on_pending_action = on_pending_action
        self.credential_release_guard = credential_release_guard
        self.strategy_aware_typing = strategy_aware_typing
        self.playwright_input_defaults = playwright_input_defaults or PlaywrightInputDefaults()

    def _emit_pending_action(self, pending_action: PendingAction) -> None:
        if self._on_pending_action is None:
            return
        try:
            self._on_pending_action(pending_action)
        except Exception:
            LOG.warning(
                "Code block pending action sink failed",
                action_type=pending_action.action_type,
                call_name=pending_action.call_name,
            )

    def _arm_pending(self, pending_action: PendingAction) -> asyncio.TimerHandle | None:
        if self._on_pending_action is None:
            return None
        # A timer handle over a plain callback, never a task: the OTel asyncio instrumentor wraps
        # every scheduled coroutine, and a coroutine cancelled before its first step is dropped
        # inside that wrapper, which CPython reports as a "never awaited" RuntimeWarning. Cancelling
        # a handle is also synchronous, so the guarded call's finally never awaits and can no longer
        # swallow a cancellation aimed at the caller.
        return asyncio.get_running_loop().call_later(
            pending_action.threshold_seconds, self._emit_pending_action, pending_action
        )

    async def await_pending_aware(self, awaitable: Awaitable[Any], call_name: str) -> Any:
        if self._on_pending_action is None:
            return await awaitable
        pending_handle = self._arm_pending(
            PendingAction(
                call_name=call_name,
                threshold_seconds=PENDING_CALL_DELAY_SECONDS,
                code_line=_frame_user_line(),
            )
        )
        if pending_handle is None:
            return await awaitable
        try:
            return await awaitable
        finally:
            pending_handle.cancel()

    async def before_call(
        self,
        target: Any,
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        if self.credential_release_guard is not None:
            await self.credential_release_guard.enforce(target, name, args, kwargs)
        await _cover_typed_secret(target, name, args, kwargs)

    def begin_failure_operation(self) -> int:
        self.failed_locator_exception = None
        self.failed_locator = None
        self.failed_page = None
        # The nav code survives later calls: block code may click or screenshot before re-raising, and
        # failure_nav_error_code only hands it back for the exception that navigated.
        return self.begin_document_operation()

    def begin_document_operation(self) -> int:
        """Opens a call's document-association window, leaving the last failed call in place."""
        self.failure_operation_generation += 1
        self.activity += 1
        return self.failure_operation_generation

    def hand_out(self, value: Any) -> Any:
        """Gives block code ``value`` unwrapped. Calls on a driver object are not recorded, so taking one is activity."""
        if not isinstance(value, str | dict | None):
            self.activity += 1
        return value

    def observe_documents(self, page: Page) -> None:
        """Watch ``page``'s main-frame document requests and what it sends; read-only, removed by
        detach_document_observers."""
        handlers: list[tuple[str, Callable[..., None]]] = [
            ("request", lambda request: self._on_sending_request(page, request)),
            ("request", lambda request: self._on_document_request(page, request)),
            ("response", lambda response: self._on_document_response(page, response)),
            ("requestfailed", lambda request: self._on_document_request_failed(page, request)),
        ]
        # The raw-CDP engine emits no load or DOMContentLoaded events, so its milestones stay unknown.
        with suppress(Exception):
            if not isinstance(page.main_frame, _FrameIdentified):
                handlers += [
                    ("framenavigated", lambda frame: self._on_frame_navigated(page, frame)),
                    ("framenavigated", lambda frame: self._on_main_frame_navigated(page, frame)),
                    ("domcontentloaded", lambda _page: self._on_document_milestone(page, "domcontentloaded")),
                    ("load", lambda _page: self._on_document_milestone(page, "load")),
                ]
        for event, handler in handlers:
            with suppress(Exception):
                page.on(event, handler)  # type: ignore[call-overload]
                self._document_listeners.append((page, event, handler))
                if event == "framenavigated":
                    self.frame_commits.setdefault(id(page), 0)
                    self.main_frame_commits.setdefault(id(page), 0)

    def detach_document_observers(self) -> None:
        listeners, self._document_listeners = self._document_listeners, []
        for page, event, handler in listeners:
            with suppress(Exception):
                page.remove_listener(event, handler)

    def _on_sending_request(self, page: Page, request: Request) -> None:
        with suppress(Exception):
            if request.method not in _SENDING_METHODS:
                return
            call = self._newest_calls.get(id(page))
            if call is not None:
                call.sent.append(request)

    def _on_document_request(self, page: Page, request: Request) -> None:
        with suppress(Exception):
            frame = request.frame
            if not request.is_navigation_request() or frame is not page.main_frame:
                return
            # The raw-CDP engine's request.frame falls back to the main frame for a frame id it does not know.
            if (
                isinstance(request, _FrameIdentified)
                and isinstance(frame, _FrameIdentified)
                and frame.frame_id != request.frame_id
            ):
                return
            attempt = self.document_attempts.get(id(page))
            redirected_from = request.redirected_from
            if attempt is not None and redirected_from is not None and redirected_from is attempt.request:
                attempt.request = request
                attempt.origin = _document_origin(request.url)
                attempt.response_status = None
                attempt.committed_at = attempt.dcl_at = attempt.load_at = None
                return
            self._document_attempt_count += 1
            opened = _DocumentAttempt(
                attempt_id=self._document_attempt_count,
                opened_generation=self.failure_operation_generation,
                request=request,
                origin=_document_origin(request.url),
            )
            self.document_attempts[id(page)] = opened
            self._pending_document_binding = deque(
                (pending for pending in self._pending_document_binding if pending[3] is not attempt), maxlen=8
            )
            slots = self._navigation_slots.get(id(page))
            if slots:
                # Only the goto's own first request binds; the old document can start one before it.
                identity = _document_identity(request.url)
                slot = next((s for s in slots if s.attempt is None and s.target == identity), None)
                if slot is not None:
                    slot.attempt = opened

    def _on_main_frame_navigated(self, page: Page, frame: Frame) -> None:
        with suppress(Exception):
            attempt = self.document_attempts.get(id(page))
            if attempt is not None and (attempt.aborted or attempt.response_status is None):
                # A navigation that was aborted, or has no response yet, cannot be the one committing. A goto it
                # failed to interrupt can: Chromium reports the loser between that goto's response and its commit.
                newest = attempt
                attempt = next(
                    (
                        slot.attempt
                        for slot in self._navigation_slots.get(id(page), ())
                        if slot.attempt is not None and slot.attempt is not newest
                    ),
                    None,
                )
            if (
                attempt is None
                or frame is not page.main_frame
                or attempt.committed_at is not None
                or attempt.response_status is None
                or attempt.aborted
                or _without_fragment(frame.url) != _without_fragment(attempt.request.url)
            ):
                return
            attempt.committed_at = time.monotonic()
            self._committed_attempts[id(page)] = attempt

    def _on_frame_navigated(self, page: Page, frame: Frame) -> None:
        self.frame_commits[id(page)] += 1
        if frame is page.main_frame:
            self.main_frame_commits[id(page)] += 1

    def _on_document_milestone(self, page: Page, milestone: Literal["domcontentloaded", "load"]) -> None:
        with suppress(Exception):
            attempt = self._committed_attempts.get(id(page))
            if attempt is None or attempt.committed_at is None:
                return
            if milestone == "domcontentloaded" and attempt.dcl_at is None:
                attempt.dcl_at = time.monotonic()
            elif milestone == "load" and attempt.load_at is None:
                attempt.load_at = time.monotonic()

    def open_navigation_slot(self, page: Page, target_url: str | None) -> _NavigationSlot:
        target = None
        with suppress(Exception):
            target = _document_identity(target_url) if target_url is not None else None
        slot = _NavigationSlot(started=time.monotonic(), target=target)
        self._navigation_slots.setdefault(id(page), []).append(slot)
        return slot

    def close_navigation_slot(self, page: Page, slot: _NavigationSlot) -> None:
        slots = self._navigation_slots.get(id(page))
        if slots is not None and slot in slots:
            slots.remove(slot)
            if not slots:
                del self._navigation_slots[id(page)]

    def navigation_observation(
        self, page: Page, slot: _NavigationSlot, kwargs: dict[str, Any]
    ) -> NavigationObservation:
        wait_until = kwargs.get("wait_until")
        attempt = slot.attempt
        # A navigation the browser aborted before it committed, such as one that became a download, reported nothing.
        reported = attempt if attempt is not None and not attempt.aborted else None
        latest = self.document_attempts.get(id(page))
        return NavigationObservation(
            attempt_id=attempt.attempt_id if attempt is not None else None,
            requested_wait_until=(
                cast(NavigationWaitUntil, wait_until)
                if isinstance(wait_until, str) and wait_until in _NAVIGATION_WAIT_STATES
                else None
            ),
            response_status=reported.response_status if reported is not None else None,
            commit_ms=_elapsed_ms(slot.started, reported.committed_at) if reported is not None else None,
            domcontentloaded_ms=_elapsed_ms(slot.started, reported.dcl_at) if reported is not None else None,
            load_ms=_elapsed_ms(slot.started, reported.load_at) if reported is not None else None,
            elapsed_ms=int((time.monotonic() - slot.started) * 1000),
            # Unknown without an attempt of its own. A later download leaves this goto's document in place.
            superseded=(
                None if attempt is None else latest is not None and latest is not attempt and not latest.aborted
            ),
        )

    def _on_document_response(self, page: Page, response: Response) -> None:
        with suppress(Exception):
            attempt = self.document_attempts.get(id(page))
            if attempt is not None and response.request is attempt.request:
                attempt.response_status = response.status

    def _on_document_request_failed(self, page: Page, request: Request) -> None:
        with suppress(Exception):
            attempt = self.document_attempts.get(id(page))
            if attempt is None or request is not attempt.request:
                return
            failure = request.failure
            driver_code = driver_nav_error_code(failure) if isinstance(failure, str) else None
            # Chromium reports a navigation that became a download, and a cancelled one, as ERR_ABORTED.
            if driver_code == _ABORTED_NAVIGATION_CODE:
                if attempt.committed_at is None:
                    attempt.aborted = True
                return
            attempt.failed = True
            attempt.driver_code = driver_code
            pending_to_resolve = [p for p in self._pending_document_binding if p[3] is attempt]
            for pending in pending_to_resolve:
                self._resolve_document_failure(*pending)

    def bind_document_failure(self, exc: BaseException, generation: int, page: Page | None) -> None:
        attempt = self.document_attempts.get(id(page)) if page is not None else None
        if attempt is None or generation < self.document_failure_generation:
            _stamp_document_failure(exc, None)
            return
        # The latest call's trigger is the call before it. A call still in flight when later calls began
        # can only be waiting on a document opened after it started.
        floor = generation - 1 if generation == self.failure_operation_generation else generation
        if not attempt.failed:
            _stamp_document_failure(exc, None)
            # The driver can report the document's failure after the wait raised; readers see the stamp later.
            self._pending_document_binding.append((exc, generation, floor, attempt))
            return
        self._resolve_document_failure(exc, generation, floor, attempt)

    def _resolve_document_failure(
        self, exc: BaseException, generation: int, floor: int, attempt: _DocumentAttempt
    ) -> None:
        if generation < self.document_failure_generation:
            return
        receipt = DocumentFailureReceipt(
            attempt_id=attempt.attempt_id,
            origin=attempt.origin,
            driver_code=attempt.driver_code,
            response_status=attempt.response_status,
            relation="associated" if attempt.opened_generation >= floor else "context",
        )
        self.document_failure = (exc, receipt)
        self.document_failure_generation = generation
        _stamp_document_failure(exc, receipt)

    def call_effects(self) -> dict[str, CallEffect]:
        """By action id, for every recorded call that ran on a page."""
        effects: dict[str, CallEffect] = {}
        next_address: dict[int, str] = {}
        for call in reversed(self._call_starts):
            page_id = id(call.page)
            after = next_address[page_id] if page_id in next_address else _page_address(call.page)
            moved = after.partition("#")[0] != call.address.partition("#")[0]
            effects[call.action_id] = CallEffect(tuple(call.sent), after if moved else None, call.address)
            next_address[page_id] = call.address
        return effects

    def _reserve_action_order(self) -> int:
        action_order = self._next_action_order
        self._next_action_order += 1
        return action_order

    async def record(
        self,
        action_type: ActionType,
        name: str,
        target: str | None,
        call: Callable[[], Awaitable[Any]],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        description: str | None = None,
        failure_locator: Locator | None = None,
        failure_page: Page | None = None,
        record_boolean_response: bool = False,
        workflow_run_id: str | None = None,
        record_failure_type_only: bool = False,
        extra_output: dict[str, Any] | None = None,
        document_page: Page | None = None,
        navigation_page: Page | None = None,
    ) -> Any:
        """``extra_output`` is read after ``call`` settles, so the call can fill it on its failure path too.
        ``navigation_page`` is set only for a goto on that page's main frame, whose failure carries its own document."""
        generation = self.begin_failure_operation()
        started = time.monotonic()
        started_wall = naive_utc_now()
        code_line = _frame_user_line()
        action_order = self._reserve_action_order()
        action_id = generate_action_id()
        call_page = failure_page if failure_page is not None else document_page
        if call_page is not None:
            call_start = _CallStart(action_id, call_page, _page_address(call_page))
            self._call_starts.append(call_start)
            self._newest_calls[id(call_page)] = call_start
        # Input values may be credentials (incl. derived TOTP codes); never describe them.
        describe_args = () if action_type == ActionType.INPUT_TEXT else args
        common_fields = dict(
            # Stable id assigned once so the streamed write and the end-of-block batch upsert the same row.
            action_id=action_id,
            action_type=action_type,
            status=ActionStatus.completed,
            action_order=action_order,
            workflow_run_id=workflow_run_id,
            # A reader-facing prompt (page.extract/complete) is the action's own copy; prefer it over
            # the "page.method arg" form so the timeline reads as plain language even when the editor's
            # derived step is missing or stale and the UI falls back to this description.
            description=description if description is not None else _describe(name, target, describe_args),
            output={"code_line": code_line},
        )
        action = _action_from_fields(
            action_type,
            {**common_fields, **_recorded_action_fields(action_type, name, target, args, kwargs)},
            warning="Failed to instantiate recorded action subclass, falling back to base Action",
        )
        pending_handle = self._arm_pending(
            PendingAction(
                call_name=name,
                threshold_seconds=PENDING_CALL_DELAY_SECONDS,
                code_line=code_line,
                action_type=action_type,
                action_order=action_order,
            )
        )
        navigation_slot = (
            self.open_navigation_slot(navigation_page, _navigation_target_url(action_type, args, kwargs))
            if navigation_page is not None
            else None
        )
        self.open_calls += 1
        try:
            result = await call()
            if record_boolean_response and isinstance(result, bool):
                action.response = str(result).lower()
        except BaseException as exc:
            action.status = ActionStatus.failed
            # Generous rather than tight: the persistence path masks secrets by exact match, so a
            # tight bound here could split one into an unmatched fragment. It cannot be unbounded --
            # redact_codeblock_parameter_values counts disclosure characters across the whole payload
            # and returns a replacement string past its budget, which would drop the row entirely.
            # A user-defined __str__ can raise or return a non-str. Unguarded, that replaces the
            # browser's failure with its own and skips both last_exception and the re-raise below,
            # so the run would lose the fault this line exists to report.
            if record_failure_type_only:
                action.response = type(exc).__name__
            else:
                try:
                    captured = str(exc)[:RECORDED_FAILURE_CAPTURE_MAX_CHARS]
                except BaseException:
                    captured = ""
                action.response = captured or type(exc).__name__
            self.last_exception = exc
            _stamp_failure_page(exc, failure_locator, call_page)
            if name == "locator.fill" and failure_locator is not None:
                # The activity already includes this call's own end, which is counted below.
                _stamp_timed_out_call(
                    exc,
                    _FillTimeout,
                    self,
                    call_page,
                    partial(_locator_match_set, failure_locator),
                    self.activity + 1,
                )
            # A navigation's own failure is reported by its nav code, never as an associated document.
            if action_type in _NAVIGATION_ACTION_TYPES:
                _stamp_document_failure(exc, None)
                if navigation_page is not None and navigation_slot is not None:
                    with suppress(Exception):
                        _stamp_navigation_observation(
                            exc, self.navigation_observation(navigation_page, navigation_slot, kwargs)
                        )
            else:
                self.bind_document_failure(
                    exc, generation, document_page if document_page is not None else failure_page
                )
            if generation == self.failure_operation_generation:
                self.failed_locator_exception = exc
                self.failed_locator = failure_locator
                self.failed_page = failure_page
                if action_type in _NAVIGATION_ACTION_TYPES:
                    self.failed_nav_error_code_exception = exc
                    self.failed_nav_error_code = await reported_nav_error_code(
                        exc, _navigation_target_url(action_type, args, kwargs)
                    )
            raise
        finally:
            self.activity += 1
            self.open_calls -= 1
            if navigation_page is not None and navigation_slot is not None:
                self.close_navigation_slot(navigation_page, navigation_slot)
            if pending_handle is not None:
                pending_handle.cancel()
            duration_ms = int((time.monotonic() - started) * 1000)
            action.started_at = started_wall
            action.finished_at = naive_utc_now()
            if isinstance(action.output, dict):
                action.output["duration_ms"] = duration_ms
                if extra_output:
                    action.output.update(extra_output)
            self.actions.append(action)
            if self._on_action is not None:
                try:
                    await self._on_action(action)
                except Exception:
                    LOG.warning("Code block action sink failed", action_type=action_type)
            self.last_call_returned_at = time.monotonic()
        return result


def _wrap_recording_result(
    value: Any,
    recorder: _Recorder,
    selector: str | None,
    owner: RecordingPage | None = None,
    page: Page | None = None,
) -> Any:
    if isinstance(value, list):
        return [_wrap_recording_result(item, recorder, selector, owner, page) for item in value]
    if not type(value).__module__.startswith("playwright."):
        return value
    type_name = type(value).__name__
    if type_name in _RECORDABLE_HANDLE_TYPE_NAMES:
        return RecordingLocator(value, recorder, selector, page)
    if owner is None and page is not None:
        # A locator or element handle call (el.owner_frame()) knows only its raw page; the proxy recording
        # that page owns the frames it hands back, as it does for the page's own calls.
        cached = recorder.page_proxies.get(id(page))
        owner = cached[1] if cached is not None and cached[0] is page else None
    # A call can hand back a page or a frame too -- page.frame(name=...), page.opener(), a popup --
    # and navigating through one of those has to be recorded like any other. ``owner`` is the page
    # the call was made on, so a frame from a second tab is bound to that tab rather than the first.
    if owner is not None and type_name == "Frame":
        return owner._wrap_frame(value)
    if owner is not None and type_name == "Page":
        return owner._wrap_page(value)
    return value


def _wrap_call_result(
    value: Any,
    recorder: _Recorder,
    selector: str | None,
    call_name: str,
    owner: RecordingPage | None = None,
    page: Page | None = None,
) -> Any:
    if inspect.isawaitable(value):

        async def resolve() -> Any:
            return _wrap_recording_result(
                await recorder.await_pending_aware(value, call_name), recorder, selector, owner, page
            )

        return resolve()
    return _wrap_recording_result(value, recorder, selector, owner, page)


def _unchanged(value: Any) -> Any:
    return value


def _wrap_if_page(wrap: Callable[[Any], Any], value: Any) -> Any:
    # expect_event also yields downloads, requests and the like, so only a page is wrapped.
    return wrap(value) if type(value).__name__ == "Page" else value


def _bind_document_failure_on_raise(
    value: Any,
    recorder: _Recorder,
    generation: int,
    page: Page | None,
    *,
    failed_locator: Locator | None = None,
    event_value: Callable[[Any], Any] = _unchanged,
    visibility_match_set: Callable[[], _MatchSet | None] | None = None,
) -> Any:
    def fail(exc: BaseException) -> None:
        if visibility_match_set is not None:
            _stamp_timed_out_call(exc, _VisibilityWait, recorder, page, visibility_match_set, recorder.activity)
        recorder.bind_document_failure(exc, generation, page)
        _stamp_failure_page(exc, failed_locator, page)
        if failed_locator is not None and generation == recorder.failure_operation_generation:
            recorder.failed_locator_exception = exc
            recorder.failed_locator = failed_locator
            recorder.failed_page = page

    # An expect_* wait raises from __aexit__ or from its info's value, after the body's trigger began.
    if isinstance(value, AbstractAsyncContextManager):
        return _RecordingExpectContext(value, event_value, fail, recorder)
    if not inspect.isawaitable(value):
        return value

    async def resolve() -> Any:
        recorder.open_calls += 1
        try:
            try:
                return await value
            finally:
                recorder.activity += 1
                recorder.open_calls -= 1
        except BaseException as exc:
            fail(exc)
            raise

    return resolve()


class RecordingLocator:
    # Private worker-side hooks consumed by PlaywrightPageOperationBroker. The sandbox only
    # receives opaque markers, never this proxy instance.
    _skyvern_brokerable_handle = True

    def __init__(self, locator: Any, recorder: _Recorder, selector: str | None, page: Page | None = None) -> None:
        self.__locator = locator
        self.__recorder = recorder
        self.__selector = selector
        # An ElementHandle has no page of its own, so the page that produced it is carried along.
        self.__page = page

    def _skyvern_page_operation_argument(self) -> Any:
        return self.__locator

    def locator(self, selector_or_locator: str | Locator | RecordingLocator, **kwargs: Any) -> RecordingLocator:
        native_argument = (
            selector_or_locator._skyvern_page_operation_argument()
            if isinstance(selector_or_locator, RecordingLocator)
            else selector_or_locator
        )
        recording_selector = selector_or_locator if isinstance(selector_or_locator, str) else None
        return RecordingLocator(
            self.__locator.locator(native_argument, **kwargs),
            self.__recorder,
            recording_selector,
            self.__page,
        )

    @property
    def first(self) -> RecordingLocator:
        return RecordingLocator(self.__locator.first, self.__recorder, self.__selector, self.__page)

    @property
    def last(self) -> RecordingLocator:
        return RecordingLocator(self.__locator.last, self.__recorder, self.__selector, self.__page)

    def nth(self, index: int) -> RecordingLocator:
        return RecordingLocator(self.__locator.nth(index), self.__recorder, self.__selector, self.__page)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.__locator, name)
        if name in _LOCATOR_FACTORY_METHODS and callable(attr):

            def factory(*args: Any, **kwargs: Any) -> RecordingLocator:
                return RecordingLocator(
                    attr(*args, **kwargs), self.__recorder, _factory_selector(name, args), self.__page
                )

            return factory
        action_type = _LOCATOR_ACTION_MAP.get(name)
        if not callable(attr):
            # Locator.content_frame and FrameLocator.owner are properties that continue the chain.
            if type(attr).__name__ in _RECORDABLE_HANDLE_TYPE_NAMES:
                return RecordingLocator(attr, self.__recorder, self.__selector, self.__page)
            return self.__recorder.hand_out(attr)
        if action_type is None:

            def forwarded(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_failure_operation()
                value = _wrap_call_result(
                    attr(*args, **kwargs), self.__recorder, self.__selector, f"locator.{name}", page=self.__page
                )
                return _bind_document_failure_on_raise(
                    value,
                    self.__recorder,
                    generation,
                    self.__page,
                    failed_locator=self.__locator,
                    visibility_match_set=(
                        partial(_locator_match_set, self.__locator)
                        if name == "wait_for" and _waits_until_visible(kwargs)
                        else None
                    ),
                )

            return forwarded

        async def recorded(*args: Any, **kwargs: Any) -> Any:
            async def call() -> Any:
                if self.__recorder.strategy_aware_typing and name in ("fill", "type"):
                    inspect.signature(attr).bind(*args, **kwargs)
                await self.__recorder.before_call(self.__locator, f"locator.{name}", args, kwargs)
                if (
                    self.__recorder.strategy_aware_typing
                    and name in ("fill", "type")
                    and hasattr(self.__locator, "page")
                    and kwargs.keys() <= _LOCATOR_STRATEGY_INPUT_OPTIONS
                ):
                    value = kwargs.get("value" if name == "fill" else "text", args[0] if args else None)
                    if isinstance(value, str):
                        authored_timeout = kwargs.get("timeout")
                        if authored_timeout is None or isinstance(authored_timeout, int | float):
                            timeout = _effective_playwright_timeout(
                                self.__recorder.playwright_input_defaults,
                                authored_timeout,
                            )
                            force = kwargs.get("force")
                            delay = kwargs.get("delay")
                            no_wait_after = kwargs.get("no_wait_after")
                            if force is None and delay is None and no_wait_after is None:
                                return await strategy_aware_input(
                                    self.__locator,
                                    value,
                                    clear=name == "fill",
                                    timeout=timeout,
                                )
                            return await strategy_aware_input(
                                self.__locator,
                                value,
                                clear=name == "fill",
                                timeout=timeout,
                                force=force,
                                delay=delay,
                                no_wait_after=no_wait_after,
                            )
                native_args = (
                    tuple(
                        arg._skyvern_page_operation_argument() if isinstance(arg, RecordingLocator) else arg
                        for arg in args
                    )
                    if name == "drag_to"
                    else args
                )
                return await attr(*native_args, **kwargs)

            return await self.__recorder.record(
                action_type,
                f"locator.{name}",
                self.__selector,
                call,
                args,
                kwargs,
                failure_locator=self.__locator,
                failure_page=self.__page,
                document_page=self.__page,
            )

        return recorded


class RecordingKeyboard:
    def __init__(self, keyboard: Any, recorder: _Recorder, page: Any = None) -> None:
        self.__keyboard = keyboard
        self.__recorder = recorder
        self.__page = page

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.__keyboard, name)
        if not callable(attr):
            return attr
        if name in ("type", "insert_text"):

            async def guarded(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_failure_operation()

                async def call() -> Any:
                    await self.__recorder.before_call(self.__page, f"keyboard.{name}", args, kwargs)
                    return await attr(*args, **kwargs)

                return await _bind_document_failure_on_raise(
                    self.__recorder.await_pending_aware(call(), f"keyboard.{name}"),
                    self.__recorder,
                    generation,
                    self.__page,
                )

            return guarded
        if name != "press":

            def forwarded(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_failure_operation()
                value = _wrap_call_result(attr(*args, **kwargs), self.__recorder, None, f"keyboard.{name}")
                return _bind_document_failure_on_raise(value, self.__recorder, generation, self.__page)

            return forwarded

        async def recorded(*args: Any, **kwargs: Any) -> Any:
            return await self.__recorder.record(
                ActionType.KEYPRESS,
                "keyboard.press",
                None,
                lambda: attr(*args, **kwargs),
                args,
                kwargs,
                document_page=self.__page,
            )

        return recorded


# Page-level waits that yield another page. ``expect_event`` is included because the canonical
# popup flow is spelled both ways.
_PAGE_EVENT_CONTEXT_METHODS = frozenset({"expect_popup", "expect_event"})


class _RecordingEventInfo:
    """Wraps the ``EventInfo`` an ``expect_*`` block yields, so the page it resolves to is recorded.

    Only ``value`` is answered here; everything else is the real object's.
    """

    def __init__(
        self, info: Any, wrap: Callable[[Any], Any], fail: Callable[[BaseException], None], recorder: _Recorder
    ) -> None:
        self.__info = info
        self.__recorder = recorder
        self.__wrap = wrap
        self.__fail = fail

    @property
    def value(self) -> Any:
        async def resolve() -> Any:
            try:
                value = await self.__info.value
            except BaseException as exc:
                self.__fail(exc)
                raise
            return self.__recorder.hand_out(self.__wrap(value))

        return resolve()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__info, name)


class _RecordingExpectContext:
    """The async context manager an ``expect_*`` call returns, yielding a recorded ``EventInfo``."""

    def __init__(
        self,
        manager: AbstractAsyncContextManager[Any],
        wrap: Callable[[Any], Any],
        fail: Callable[[BaseException], None],
        recorder: _Recorder,
    ) -> None:
        self.__manager = manager
        self.__recorder = recorder
        self.__wrap = wrap
        self.__fail = fail

    async def __aenter__(self) -> Any:
        return _RecordingEventInfo(await self.__manager.__aenter__(), self.__wrap, self.__fail, self.__recorder)

    async def __aexit__(self, *exc_info: Any) -> Any:
        try:
            return await self.__manager.__aexit__(*exc_info)
        except BaseException as exc:
            self.__fail(exc)
            raise


class RecordingBrowserContext:
    def __init__(
        self,
        context: BrowserContext,
        recorder: _Recorder,
        wrap_page: Callable[[Any], Any],
        intercept_timeout: bool,
        page: Page,
    ) -> None:
        self.__context = context
        self.__recorder = recorder
        self.__wrap_page = wrap_page
        self.__intercept_timeout = intercept_timeout
        # A failed context wait is bound to the page whose context this is.
        self.__page = page

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.__context, name)
        # Another tab is still this block's page: navigating through one has to be recorded, or its
        # failure reports no destination and the driver's code is refused.
        if name == "pages":
            return [self.__wrap_page(page) for page in attr]
        if name == "new_page" and callable(attr):

            async def new_page(*args: Any, **kwargs: Any) -> Any:
                return self.__wrap_page(await attr(*args, **kwargs))

            return new_page
        # A popup arrives through an event wait rather than a call that names it, and navigating
        # through one has to be recorded like any other page.
        if name in ("expect_page", "expect_event") and callable(attr):

            def expect_page(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_document_operation()
                return _bind_document_failure_on_raise(
                    attr(*args, **kwargs),
                    self.__recorder,
                    generation,
                    self.__page,
                    event_value=(
                        self.__wrap_page if name == "expect_page" else partial(_wrap_if_page, self.__wrap_page)
                    ),
                )

            return expect_page
        if name == "wait_for_event" and callable(attr):

            async def wait_for_event(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_document_operation()
                awaited = await _bind_document_failure_on_raise(
                    attr(*args, **kwargs), self.__recorder, generation, self.__page
                )
                return _wrap_if_page(self.__wrap_page, awaited)

            return wait_for_event
        if name != "set_default_timeout" or not callable(attr) or not self.__intercept_timeout:
            return self.__recorder.hand_out(attr)

        def set_default_timeout(timeout: float) -> None:
            attr(timeout)
            self.__recorder.playwright_input_defaults.set_context_timeout(timeout)

        return set_default_timeout


class RecordingFrame:
    """Passes Frame calls through, recording navigation and the main frame's locators and handles.

    Inline code can navigate through ``page.main_frame`` or ``page.frames[n]``. Those calls never
    reach the page proxy, so without this a frame navigation records no destination and its failure
    carries no driver code.
    """

    # Brokerable like the raw Frame it replaces: the worker registers a handle for it and the
    # sandbox receives only the opaque marker (PlaywrightPageOperationBroker).
    _skyvern_brokerable_handle = True

    def _skyvern_page_operation_argument(self) -> Any:
        return self.__frame

    def __init__(self, frame: Any, recorder: _Recorder, wrap: Callable[[Any], Any], page: Any) -> None:
        self.__frame = frame
        self.__recorder = recorder
        self.__wrap = wrap
        self.__page = page

    def __getattr__(self, name: str) -> Any:
        # Answered before the underlying attribute is read: this is the page the proxy was built
        # for, not something forwarded, so it must not depend on the raw frame exposing it.
        if name == "page":
            return self.__page
        attr = getattr(self.__frame, name)
        # A frame reached through another frame navigates the same way, so the wrapping has to
        # follow the tree rather than stop at the one frame the page handed out.
        if name == "child_frames":
            return [self.__wrap(frame) for frame in attr]
        if name == "parent_frame":
            return self.__wrap(attr) if attr is not None else None
        if not callable(attr):
            return attr
        page = self.__page._underlying_page
        # Only the main frame's locators and handles are the page's own; a child frame's stay unrecorded.
        locator_factory = name in ("locator", "frame_locator") or name in _LOCATOR_FACTORY_METHODS
        wrap_for_page = (locator_factory or name in _HANDLE_RETURNING_METHODS) and self.__frame is page.main_frame
        # A locator factory starts no browser call, so like the page's it opens no new failure window.
        if locator_factory:
            if not wrap_for_page:
                return self.__recorder.hand_out(attr)

            def factory(*args: Any, **kwargs: Any) -> RecordingLocator:
                selector = args[0] if name == "locator" and args and isinstance(args[0], str) else None
                return RecordingLocator(
                    attr(*args, **kwargs), self.__recorder, selector or _factory_selector(name, args), page
                )

            return factory
        # A sync query such as is_detached() starts no browser work, and the secure broker calls it around
        # every page operation; opening a window for it would demote the next wait's receipt to context.
        if not (inspect.iscoroutinefunction(attr) or name.startswith("expect_")):
            return attr
        if name != "goto":

            def forwarded(*args: Any, **kwargs: Any) -> Any:
                generation = self.__recorder.begin_document_operation()
                value = attr(*args, **kwargs)
                if wrap_for_page:
                    value = _wrap_call_result(
                        value, self.__recorder, _factory_selector(name, args), f"frame.{name}", page=page
                    )
                return _bind_document_failure_on_raise(
                    value,
                    self.__recorder,
                    generation,
                    page,
                    visibility_match_set=(
                        partial(_selector_wait_match_set, page, self.__recorder, args, kwargs)
                        if name == "wait_for_selector" and wrap_for_page and _waits_until_visible(kwargs)
                        else None
                    ),
                )

            return forwarded

        async def goto(*args: Any, **kwargs: Any) -> Any:
            async def call() -> Any:
                return await attr(*args, **kwargs)

            navigation_page = None
            with suppress(Exception):
                navigation_page = page if self.__frame is page.main_frame else None
            return await self.__recorder.record(
                ActionType.GOTO_URL,
                "frame.goto",
                None,
                call,
                args,
                kwargs,
                failure_page=page,
                navigation_page=navigation_page,
            )

        return goto


def _navigation_target_url(action_type: ActionType, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str | None:
    # Only goto names its target. Back, forward and reload move within history the browser already
    # reached, where a host that never resolved is not the failure being explained.
    if action_type != ActionType.GOTO_URL:
        return None
    return _string_value(kwargs.get("url", _arg(args, 0)))


class RecordingPage:
    """Proxy that records mapped Playwright calls as Actions.

    Recordings are telemetry, not a tamper-proof audit trail.
    """

    # Brokerable like the raw Page it replaces, for a page handed back by another page of the run.
    _skyvern_brokerable_handle = True

    @classmethod
    def _sharing_recorder(cls, page: Any, recorder: _Recorder) -> RecordingPage:
        """A proxy over another page of the same run, writing into the same recorder."""
        proxy = cls.__new__(cls)
        proxy.__page = page
        proxy.__frame_proxies = {}
        proxy.__recorder = recorder
        recorder.page_proxies[id(page)] = (page, proxy)
        recorder.observe_documents(page)
        return proxy

    def _wrap_frame(self, frame: Any) -> Any:
        return self.__recording_frame(frame)

    def _wrap_page(self, page: Any) -> Any:
        return self.__recording_page(page)

    def __claim_popup(self, page: Page) -> RecordingPage:
        # Playwright still yields a popup that closed before the block read it; it is wrapped but not
        # claimed, so failure evidence never names a tab that is already gone.
        if not page.is_closed():
            self.__recorder.claimed_popups[id(page)] = page
        return self.__recording_page(page)

    def __recording_page(self, page: Any) -> Any:
        if page is self.__page:
            return self
        cached = self.__recorder.page_proxies.get(id(page))
        if cached is None:
            return RecordingPage._sharing_recorder(page, self.__recorder)
        return cached[1]

    def __recording_frame(self, frame: Any) -> Any:
        cached = self.__frame_proxies.get(id(frame))
        if cached is None:
            cached = (frame, RecordingFrame(frame, self.__recorder, self.__recording_frame, self))
            self.__frame_proxies[id(frame)] = cached
        return cached[1]

    def __init__(
        self,
        page: Any,
        on_action: OnAction | None = None,
        credential_release_guard: CredentialReleaseGuard | None = None,
        on_pending_action: OnPendingAction | None = None,
        strategy_aware_typing: bool = False,
        playwright_input_defaults: PlaywrightInputDefaults | None = None,
    ) -> None:
        self.__page = page
        # One proxy per underlying frame, so callers comparing page.main_frame with page.frames[0]
        # still see the same object. Keyed by identity rather than the frame itself, which is not
        # required to be hashable; the stored frame keeps that identity from being reused.
        self.__frame_proxies: dict[int, tuple[Any, Any]] = {}
        self.__recorder = _Recorder(
            on_action,
            credential_release_guard,
            on_pending_action,
            strategy_aware_typing=strategy_aware_typing,
            playwright_input_defaults=playwright_input_defaults,
        )
        self.__recorder.page_proxies[id(page)] = (page, self)
        self.__recorder.observe_documents(page)

    @property
    def _underlying_page(self) -> Page:
        """The raw Playwright page this proxy wraps, for trusted platform consumers only.

        Private (like the other ``_``-prefixed platform methods here) so the code-block safety validator's
        refusal of underscore-prefixed access keeps authored snippets from reaching the unrecorded page
        behind the recording and credential guards; a caller reaches it only after ``isinstance``.
        """
        return self.__page

    def _pinned_locator(self) -> Callable[[str], RecordingLocator] | None:
        """Recorded locators from the raw page class's own `locator`, fixed now for trusted platform helpers: authored
        code can reach the raw page through `locator(...).page` and shadow `locator` on that instance."""
        locate = getattr(type(self.__page), "locator", None)
        if locate is None:
            return None
        page, recorder = self.__page, self.__recorder
        return lambda selector: RecordingLocator(locate(page, selector), recorder, selector, page)

    @property
    def _credential_release_guard(self) -> CredentialReleaseGuard | None:
        """The armed guard for this block, for trusted platform consumers only; ``None`` when the
        block declared no credential whose saved login site yields a release scope."""
        return self.__recorder.credential_release_guard

    def recorded_actions(self) -> list[Action]:
        return sorted(self.__recorder.actions, key=lambda action: cast(int, action.action_order))

    def last_recorded_exception(self) -> BaseException | None:
        return self.__recorder.last_exception

    def failure_locator(self, exception: BaseException) -> Locator | None:
        return self.__recorder.failed_locator if self.__recorder.failed_locator_exception is exception else None

    def _claimed_popups(self) -> list[Page]:
        return list(self.__recorder.claimed_popups.values())

    def failure_page(self, exception: BaseException) -> Page | None:
        """The raw page the call that raised ``exception`` ran on, whether through the page, one of
        its frames or a locator; None when the exception did not come from a recorded call."""
        recorder = self.__recorder
        if recorder.failed_locator_exception is not exception:
            return None
        # An ElementHandle has no page attribute; its RecordingLocator carried the page that produced it.
        if recorder.failed_locator is not None and not is_element_handle(recorder.failed_locator):
            return recorder.failed_locator.page
        return recorder.failed_page

    def failing_tab(self, exception: BaseException) -> Page | None:
        """The raw page the call that raised ``exception`` ran on, whatever ran concurrently since; a wrapped
        failure gives None."""
        return _stamped_failure_page(exception)

    def failure_nav_error_code(self, exception: BaseException) -> str | None:
        """The driver code of the navigation that raised ``exception``, or None.

        Bound to the exception rather than to the page so an earlier navigation's code cannot attach
        to a later failure that never navigated.
        """
        recorder = self.__recorder
        return recorder.failed_nav_error_code if recorder.failed_nav_error_code_exception is exception else None

    def last_failed_nav_error_code(self) -> str | None:
        return self.__recorder.failed_nav_error_code

    def failure_document_receipt(self, exception: BaseException) -> DocumentFailureReceipt | None:
        """The failed document bound to ``exception``; an exception raised over the last failed call
        (an authored wrapper) only gets that call's receipt as context."""
        recorder = self.__recorder
        if recorder.document_failure is None:
            return None
        bound_exception, receipt = recorder.document_failure
        if bound_exception is exception:
            return receipt
        try:
            stamps = BaseException.__getattribute__(exception, "__dict__")
        except Exception:
            stamps = {}
        if DOCUMENT_FAILURE_ATTRIBUTE in stamps:
            stamped = stamps[DOCUMENT_FAILURE_ATTRIBUTE]
            return stamped if isinstance(stamped, DocumentFailureReceipt) else None
        if recorder.document_failure_generation == recorder.failure_operation_generation:
            return replace(receipt, relation="context")
        return None

    def _call_effects(self) -> dict[str, CallEffect]:
        return self.__recorder.call_effects()

    def _main_frame_commits(self) -> int | None:
        return self.__recorder.main_frame_commits.get(id(self.__page))

    def _note_still_loading(self, seconds: float, requests: list[str]) -> None:
        earlier = self.__recorder.page_still_loading or PageStillLoading(seconds=0)
        self.__recorder.page_still_loading = PageStillLoading(
            seconds=max(seconds, earlier.seconds),
            requests=list(dict.fromkeys([*earlier.requests, *requests]))[:MAX_STILL_LOADING_REQUESTS],
        )

    def _still_loading(self) -> PageStillLoading | None:
        return self.__recorder.page_still_loading

    def _detach_document_observers(self) -> None:
        self.__recorder.detach_document_observers()

    async def _record_solve_captcha(
        self,
        call: Callable[[], Awaitable[bool]],
        *,
        workflow_run_id: str | None,
        extra_output: dict[str, Any] | None = None,
    ) -> bool:
        return cast(
            bool,
            await self.__recorder.record(
                ActionType.SOLVE_CAPTCHA,
                "solve_captcha",
                None,
                call,
                (),
                {},
                record_boolean_response=True,
                workflow_run_id=workflow_run_id,
                record_failure_type_only=True,
                extra_output=extra_output,
            ),
        )

    async def _record_listed_page_effect(
        self,
        name: str,
        target: str | None,
        call: Callable[[], Awaitable[None]],
        tab_index: int | None = None,
    ) -> None:
        """Record a code block's effect on a sibling tab, which is a raw Page this proxy does not wrap."""
        action_type = _LISTED_PAGE_ACTION_MAP.get(name)
        if action_type is None:
            await call()
            return
        await self.__recorder.record(action_type, name, target, call, (), {"tab_index": tab_index})

    def _brokered_default_timeout(self, scope: Literal["page", "context"]) -> float | None:
        """Return the trusted timeout that a secure-runner block must restore."""
        if scope == "page":
            return self.__recorder.playwright_input_defaults.page_timeout_ms
        return self.__recorder.playwright_input_defaults.context_timeout_ms

    def _restore_brokered_default_timeout(
        self,
        scope: Literal["page", "context"],
        timeout: float | None,
    ) -> None:
        """Restore the pre-block override, including Page inheritance from BrowserContext."""
        if scope == "page":
            # The generated public wrapper forwards None to Playwright's supported optional
            # timeout setting, clearing a Page override without inspecting implementation state.
            setter = cast(Callable[[float | None], None], self.__page.set_default_timeout)
            setter(timeout)
            self.__recorder.playwright_input_defaults.restore_page_timeout(timeout)
            return
        if timeout is None:
            raise ValueError("context default timeout cannot inherit from another scope")
        self.__page.context.set_default_timeout(timeout)
        self.__recorder.playwright_input_defaults.set_context_timeout(timeout)

    def _set_brokered_default_timeout(self, scope: Literal["page", "context"], timeout: float) -> None:
        """Apply a synchronous Playwright setter received over the secure-runner transport."""
        if scope == "page":
            self.__page.set_default_timeout(timeout)
            self.__recorder.playwright_input_defaults.set_page_timeout(timeout)
            return
        if scope == "context":
            self.__page.context.set_default_timeout(timeout)
            self.__recorder.playwright_input_defaults.set_context_timeout(timeout)
            return
        raise ValueError(f"unsupported default-timeout scope: {scope}")

    def _supports_brokered_default_timeout(self) -> bool:
        # Snapshot/restore rides on playwright_input_defaults, which every recorder always has;
        # it is independent of the typing strategy, so the setter must not be gated on it.
        return True

    def locator(self, selector: str, **kwargs: Any) -> RecordingLocator:
        return RecordingLocator(self.__page.locator(selector, **kwargs), self.__recorder, selector, self.__page)

    @property
    def keyboard(self) -> RecordingKeyboard:
        return RecordingKeyboard(self.__page.keyboard, self.__recorder, page=self.__page)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.__page, name)
        if name == "context" and self.__recorder.strategy_aware_typing:
            return RecordingBrowserContext(attr, self.__recorder, self.__recording_page, True, self.__page)
        if name == "main_frame":
            return self.__recording_frame(attr)
        if name == "frames":
            return [self.__recording_frame(frame) for frame in attr]
        if name == "set_default_timeout" and self.__recorder.strategy_aware_typing and callable(attr):

            def set_default_timeout(timeout: float) -> None:
                attr(timeout)
                self.__recorder.playwright_input_defaults.set_page_timeout(timeout)

            return set_default_timeout
        if name in _LOCATOR_FACTORY_METHODS and callable(attr):

            def factory(*args: Any, **kwargs: Any) -> RecordingLocator:
                return RecordingLocator(
                    attr(*args, **kwargs), self.__recorder, _factory_selector(name, args), self.__page
                )

            return factory
        # Record direct page-level interactions (page.click/fill/press/...) and the high-level
        # SkyvernPage API (page.extract/complete/...) with the same redaction as the locator path.
        action_type = _LOCATOR_ACTION_MAP.get(name) or _PAGE_ACTION_MAP.get(name) or _HIGH_LEVEL_ACTION_MAP.get(name)
        if not callable(attr):
            return self.__recorder.hand_out(attr)
        if action_type is None:

            def forwarded(*args: Any, **kwargs: Any) -> Any:
                generation = (
                    self.__recorder.begin_document_operation()
                    if name in _PAGE_EVENT_CONTEXT_METHODS
                    else self.__recorder.begin_failure_operation()
                )
                value = _wrap_call_result(
                    attr(*args, **kwargs),
                    self.__recorder,
                    _factory_selector(name, args),
                    f"page.{name}",
                    self,
                    self.__page,
                )
                # The canonical popup flow is `async with page.expect_popup() as info`, whose value is a
                # page. Left unwrapped, navigating that popup skips the recorder like any other raw page.
                return _bind_document_failure_on_raise(
                    value,
                    self.__recorder,
                    generation,
                    self.__page,
                    event_value=(
                        self.__claim_popup if name == "expect_popup" else partial(_wrap_if_page, self.__recording_page)
                    ),
                    visibility_match_set=(
                        partial(_selector_wait_match_set, self.__page, self.__recorder, args, kwargs)
                        if name == "wait_for_selector" and _waits_until_visible(kwargs)
                        else None
                    ),
                )

            return forwarded
        record_prompt = name in _PROMPT_METHODS

        async def recorded(*args: Any, **kwargs: Any) -> Any:
            description: str | None = None
            if record_prompt:
                prompt = kwargs.get("prompt", args[0] if args else None)
                if isinstance(prompt, str) and prompt.strip():
                    description = _recorded_text(" ".join(prompt.split()))

            async def call() -> Any:
                if self.__recorder.strategy_aware_typing and name in ("fill", "type"):
                    inspect.signature(attr).bind(*args, **kwargs)
                await self.__recorder.before_call(self.__page, f"page.{name}", args, kwargs)
                if (
                    self.__recorder.strategy_aware_typing
                    and name in ("fill", "type")
                    and kwargs.keys() <= _PAGE_STRATEGY_INPUT_OPTIONS
                ):
                    selector = kwargs.get("selector", args[0] if args else None)
                    value_index = 1
                    value = kwargs.get("value" if name == "fill" else "text", _arg(args, value_index))
                    strict = kwargs.get("strict")
                    authored_timeout = kwargs.get("timeout")
                    if (
                        isinstance(selector, str)
                        and isinstance(value, str)
                        and strict in (None, False, True)
                        and (authored_timeout is None or isinstance(authored_timeout, int | float))
                    ):
                        locator = _page_strategy_input_locator(
                            self.__page,
                            selector,
                            strict,
                            self.__recorder.playwright_input_defaults,
                        )
                        timeout = _effective_playwright_timeout(
                            self.__recorder.playwright_input_defaults,
                            authored_timeout,
                        )
                        force = kwargs.get("force")
                        delay = kwargs.get("delay")
                        no_wait_after = kwargs.get("no_wait_after")
                        if force is None and delay is None and no_wait_after is None:
                            return await strategy_aware_input(
                                locator,
                                value,
                                clear=name == "fill",
                                timeout=timeout,
                            )
                        return await strategy_aware_input(
                            locator,
                            value,
                            clear=name == "fill",
                            timeout=timeout,
                            force=force,
                            delay=delay,
                            no_wait_after=no_wait_after,
                        )
                return await attr(*args, **kwargs)

            return await self.__recorder.record(
                action_type,
                f"page.{name}",
                None,
                call,
                args,
                kwargs,
                description=description,
                failure_page=self.__page,
                navigation_page=self.__page if name == "goto" else None,
            )

        return recorded


def json_safe_recorder_output(value: Any) -> Any:
    """Recursively replace leaked recorder proxies with a JSON-safe marker before a code block's
    output is registered. A raw RecordingLocator/RecordingKeyboard/RecordingPage reaching JSON
    serialization raises TypeError at the output-registration boundary, which drops the whole
    output payload and starves downstream evidence consumers.

    A leaked proxy is a generated-code defect with no meaningful serializable value, so it collapses
    to a type marker rather than its selector: a selector is only a lossy display fragment and can
    embed a resolved credential, and this runs before any masking."""
    if isinstance(value, (RecordingLocator, RecordingKeyboard, RecordingPage)):
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        # Normalize keys too: json.dumps rejects a non-primitive key outright (it never consults
        # default=), so a proxy used as a mapping key would crash serialization all the same.
        return {json_safe_recorder_output(key): json_safe_recorder_output(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe_recorder_output(item) for item in value]
    return value
