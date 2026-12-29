"""Types shared by the copilot browser-code tool and the deployment that hosts its interpreter."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from playwright.async_api import Page

# Operations that demonstrate an interaction the scout trajectory must keep, even past the
# model-facing operation cap.
DEMONSTRATED_OPERATIONS = frozenset(
    {"click", "dblclick", "tap", "fill", "type", "press", "press_sequentially", "check", "uncheck", "set_checked"}
    | {"select_option"}
)
# Page operations whose effect stays on the page until the code session restores it. Keep equal to
# BLOCK_SCOPED_PAGE_STATE_MUTATORS in codeblock/page_operation_broker.py, which cannot be imported here.
PAGE_STATE_OPERATIONS = frozenset({"set_extra_http_headers", "set_viewport_size"})
BROWSER_SESSION_UNAVAILABLE_ERROR_CODE = "browser_session_unavailable"
# A tab the code changed was neither restored nor confirmed closed, so the browser that holds it must be retired.
PAGE_STATE_UNCONFIRMED_ERROR_CODE = "page_state_unconfirmed"
# A tab the code changed was not restored, and was closed instead.
PAGE_STATE_RESTORE_FAILED_ERROR_CODE = "page_state_restore_failed"
# Page operations refused on a page a secret-carrying test ran in, because each can return a transformation of a
# secret that value-matching scrubbing cannot catch; text reads stay allowed since scrubbing covers them.
DENIED_WHILE_TAINTED = frozenset(
    {
        "screenshot",
        "pdf",
        "evaluate",
        "evaluate_all",
        "evaluate_handle",
        "eval_on_selector",
        "eval_on_selector_all",
        "wait_for_function",
        "add_script_tag",
        # Takes HTML, not a script, but a <script> element in it runs in the tainted origin.
        "set_content",
        "click_and_download",
        "cookies",
    }
)


class BrowserCodeSessionUnavailableError(Exception):
    """The deployment could not open or keep a code session; the message is safe to show the model."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        retry_after_seconds: float | None = None,
        stage: str | None = None,
        session_ended: bool = False,
        waited_seconds: float | None = None,
        lane_live_workers: int | None = None,
        lane_backlog_count: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        # Set when the refusal is a capacity one, so the model is told when to try again.
        self.retry_after_seconds = retry_after_seconds
        # Which step refused: dispatch, session_open or cell_admission.
        self.stage = stage
        # Set when the session this refusal came from is over, so the caller drops it now rather than
        # spending its next call on discovering that.
        self.session_ended = session_ended
        # Facts the refusing side observed; None when unknown.
        self.waited_seconds = waited_seconds
        self.lane_live_workers = lane_live_workers
        self.lane_backlog_count = lane_backlog_count


@dataclass(frozen=True)
class BrowserCodeOperation:
    operation: str
    selector: str | None
    # None means the operation reached the browser and no reply came back, so it may have applied.
    succeeded: bool | None
    error: str | None = None
    # Set only when a trusted readback of the filled field equals the value the fill sent.
    input_value: str | None = None
    source_url: str | None = None
    result_url: str | None = None
    # The URL a goto was asked to open; a failed goto's result_url is the browser's error page instead.
    target_url: str | None = None
    # The solver's receipt for a solve_captcha call.
    challenge: dict[str, str | None] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "selector": self.selector,
            "succeeded": self.succeeded,
            "error": self.error,
            "input_value": self.input_value,
            "source_url": self.source_url,
            "result_url": self.result_url,
            "target_url": self.target_url,
            "challenge": self.challenge,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> BrowserCodeOperation:
        return cls(
            operation=str(payload["operation"]),
            selector=payload.get("selector"),
            succeeded=payload.get("succeeded"),
            error=payload.get("error"),
            input_value=payload.get("input_value"),
            source_url=payload.get("source_url"),
            result_url=payload.get("result_url"),
            target_url=payload.get("target_url"),
            challenge=payload.get("challenge"),
        )


@dataclass(frozen=True)
class BrowserCodeCellResult:
    ok: bool
    value: Any
    stdout: str | None
    stdout_truncated: bool
    error_code: str | None
    error: str | None
    failing_line: int | None
    operations: tuple[BrowserCodeOperation, ...]
    operations_omitted: int
    session_alive: bool
    current_url: str | None
    # Every demonstrated action the cell ran, uncapped, so action evidence survives the model-facing cap.
    actions: tuple[BrowserCodeOperation, ...] = ()
    # Set when this cell ran on a fresh interpreter, which the caller cannot see for itself: the host it
    # is talking to is unchanged, and only the side that reopened knows the earlier values are gone.
    interpreter_restarted: bool = False
    # Set when the interpreter was moved to another tab since the last result, which drops every page,
    # locator and frame handle the cell holds; a move the caller did not ask for is otherwise invisible.
    handles_invalidated: bool = False
    # Set by the trusted recorder when a goto in this cell was refused for a private or internal destination.
    navigation_denied: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "value": self.value,
            "stdout": self.stdout,
            "stdout_truncated": self.stdout_truncated,
            "error_code": self.error_code,
            "error": self.error,
            "failing_line": self.failing_line,
            "operations": [operation.to_json() for operation in self.operations],
            "operations_omitted": self.operations_omitted,
            "session_alive": self.session_alive,
            "current_url": self.current_url,
            "actions": [action.to_json() for action in self.actions],
            "interpreter_restarted": self.interpreter_restarted,
            "handles_invalidated": self.handles_invalidated,
            "navigation_denied": self.navigation_denied,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> BrowserCodeCellResult:
        return cls(
            ok=bool(payload["ok"]),
            value=payload.get("value"),
            stdout=payload.get("stdout"),
            stdout_truncated=bool(payload.get("stdout_truncated", False)),
            error_code=payload.get("error_code"),
            error=payload.get("error"),
            failing_line=payload.get("failing_line"),
            operations=tuple(BrowserCodeOperation.from_json(item) for item in payload.get("operations") or ()),
            operations_omitted=int(payload.get("operations_omitted", 0)),
            session_alive=bool(payload.get("session_alive", False)),
            current_url=payload.get("current_url"),
            actions=tuple(BrowserCodeOperation.from_json(item) for item in payload.get("actions") or ()),
            interpreter_restarted=bool(payload.get("interpreter_restarted", False)),
            handles_invalidated=bool(payload.get("handles_invalidated", False)),
            navigation_denied=bool(payload.get("navigation_denied", False)),
        )


ExecutedBrowserCodeSourceStatus = Literal[
    "valid",
    "missing",
    "wrong_owner",
    "wrong_turn",
    "wrong_generation",
    "wrong_session",
    "expired",
]


@dataclass(frozen=True)
class ExecutedBrowserCodeSource:
    source: str
    execution_ok: bool
    execution_error_code: str | None
    owner_fingerprint: str
    turn_token: str
    browser_session_id: str | None
    browser_session_generation: int
    # Set when the cell ran against the last run's browser; the reference stays valid only while that
    # run is still the last one, since that browser follows the run rather than the chat.
    last_run_workflow_run_id: str | None = None


@dataclass(frozen=True)
class ExecutedBrowserCodeSourceResolution:
    status: ExecutedBrowserCodeSourceStatus
    source: str | None = None
    execution_ok: bool | None = None
    execution_error_code: str | None = None


class BrowserCodeSession(Protocol):
    @property
    def session_id(self) -> str: ...

    @property
    def page(self) -> Page: ...

    @property
    def confirmed_page(self) -> Page | None:
        """The tab the last cell is known to have finished on, or None when that is unconfirmed."""
        ...

    async def rebind(self, page: Page) -> None: ...

    async def reset_namespace(self) -> None: ...

    async def run_cell(
        self, code: str, *, timeout_seconds: float, deny_pixels: bool = False
    ) -> BrowserCodeCellResult: ...

    def last_dispatched_operation(self) -> BrowserCodeOperation | None: ...

    async def close(self) -> None: ...


@dataclass
class BrowserCodeHost:
    """The turn's code session and the browser binding it was opened or last rebound for."""

    # Names this turn's interpreter to whoever hosts it. Minted here because the host is created once
    # per turn, so the identifier lives exactly as long as the session it names.
    turn_key: str = field(default_factory=lambda: uuid.uuid4().hex)
    session: BrowserCodeSession | None = None
    browser_session_id: str | None = None
    browser_session_generation: int = 0
    sessions_opened: int = 0
    page_state_changed: bool = False
    page_state_restored_for_run: bool = False
    interrupted: bool = False
    interrupted_operation: BrowserCodeOperation | None = None
    # A cell that finished but whose call was cancelled before its result was returned.
    unreturned_cell: BrowserCodeCellResult | None = None
    source_turn_token: str = field(default_factory=lambda: uuid.uuid4().hex)
    executed_sources: dict[str, ExecutedBrowserCodeSource] = field(default_factory=dict)
    expired_source_references: set[str] = field(default_factory=set)
