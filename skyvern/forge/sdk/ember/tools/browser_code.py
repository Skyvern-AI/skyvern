"""Persistent Python browser code for the copilot, run in the deployment's isolated interpreter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import structlog
from agents import FunctionTool
from agents.run_context import RunContextWrapper
from playwright.async_api import Page

from skyvern.cli.core.session_manager import get_page, resolve_browser
from skyvern.forge import app
from skyvern.forge.sdk.ember.browser_code_contract import (
    DEMONSTRATED_OPERATIONS,
    DENIED_WHILE_TAINTED,
    PAGE_STATE_OPERATIONS,
    PAGE_STATE_RESTORE_FAILED_ERROR_CODE,
    BrowserCodeCellResult,
    BrowserCodeHost,
    BrowserCodeOperation,
    BrowserCodeSession,
    BrowserCodeSessionUnavailableError,
    ExecutedBrowserCodeSource,
    ExecutedBrowserCodeSourceResolution,
)
from skyvern.forge.sdk.ember.browser_target import (
    BROWSER_TARGET_PARAM,
    BROWSER_TARGET_PARAM_NAME,
    BrowserSessionBinding,
    last_run_facts,
    resolve_browser_session_binding,
)
from skyvern.forge.sdk.ember.enforcement import (
    HARD_BACKSTOP_ALLOWANCE_SECONDS,
    TOTAL_TIMEOUT_SECONDS,
    pending_screenshot_entry,
)
from skyvern.forge.sdk.ember.loop_detection import record_tool_step_result_for_ctx
from skyvern.forge.sdk.ember.mcp_adapter import (
    _browser_call_outcome_from_mapping,
    _browser_session_error_disposition,
    _browser_session_loss_result,
    _prepare_browser_session_for_dispatch,
    _record_browser_call_outcome,
    is_redaction_withheld,
    scrub_model_facing_tool_result,
)
from skyvern.forge.sdk.ember.nav_attribution import proxy_owns_nav_codes
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    EmberBrowserGenerationRetired,
    EmberBrowserSessionUnavailable,
    bound_call_browser_session,
    browser_evidence_commit_lock,
    browser_session_lock,
    browser_session_recovery,
    browser_session_turn,
    close_browser_session_quietly,
    effective_browser_session_id,
    mcp_browser_context,
    refuse_browser_session,
)
from skyvern.forge.sdk.ember.screenshot_utils import capturing_tool_call_id, withdraw_frame_captured_before
from skyvern.forge.sdk.workflow.reached_download_target import DownloadClaimHelperContract
from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.browser_errors import BrowserAutomationError
from skyvern.webeye.navigation import driver_nav_error_code

from ._shared import _DISCOVERY_PER_CALL_TIMEOUT_SECONDS, provider_refusal_fact
from .errors import reporting_withheld_browser
from .guardrails import _authority_tool_error
from .scouting import (
    _capture_post_interaction_screenshot,
    _mark_pending_browser_interaction_observation,
    _record_scouted_interaction,
    _take_viewport_frame,
)

LOG = structlog.get_logger()

TOOL_NAME = "run_browser_code"

# The live URL rides in every cell result, so an unreasonable one is omitted rather than returned.
CURRENT_URL_MAX_CHARS = 4096
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_TIMEOUT_SECONDS = 300.0
MAX_CODE_CHARS = 20_000
MAX_VALUE_CHARS = 32_000
SESSION_LIFETIME_SECONDS = float(TOTAL_TIMEOUT_SECONDS + HARD_BACKSTOP_ALLOWANCE_SECONDS)


NAVIGATION_DENIED_FACT = (
    "The browser that refused runs in Skyvern's cloud and reaches only public internet addresses. Skyvern also has a "
    "self-hosted deployment, which an organization's administrator runs inside its own network; a browser there can "
    "reach that network's internal addresses. It is set up outside this chat."
)


_TAINTED_PAGE_SENTENCE = (
    "After a test run that used a saved credential or a secret parameter in this browser, these are refused here "
    "for the rest of the turn: "
    + ", ".join(f"`{name}`" for name in sorted(DENIED_WHILE_TAINTED))
    + ", `page.context.request.get` and `search_web`. Locator waits, `.count()`, `.is_visible()`, text reads, "
    "clicks, fills and navigation still run; reading text is the way to inspect such a page."
)


def render_browser_code_description(pattern_calls: Sequence[str]) -> str:
    pattern_clause = (
        f" Compiled `re` patterns are accepted only by: {', '.join(pattern_calls)}." if pattern_calls else ""
    )
    return (
        f"""Run Python against the live browser in a persistent interpreter.

`target` names the browser: 'debug' (default) is the one this chat drives; 'last_run' is the one the
most recent test run executed in, when that run minted its own. A continuation on the page a run
stopped on needs 'last_run'; acting there changes that page and any submit it triggers is real.

Top-level `await` works. Variables, functions, and classes defined in one call stay available to later
run_browser_code calls in this chat turn. They are gone when the turn ends or when a result reports
`session_restarted` or `session_ended`. Set `fresh_namespace` to true to run a complete candidate without
globals or functions from earlier calls while keeping the current browser. The value of a final bare
expression is returned as `value`; `print` output is returned as `stdout`.

Browser API (async, Playwright-shaped):
- `page` is the current tab. Locators: `page.locator(css)`, `page.get_by_role(role, name=...)`,
  `get_by_text`, `get_by_label`, `get_by_placeholder`, `.first`, `.last`, `.nth(i)`, `.filter(...)`,
  `.or_(other_locator)`.
- Actions: `.click()`, `.fill(text)`, `.press(key)`, `.check()`, `.select_option(...)`, `.hover()`,
  `page.keyboard.press(key)`. `.click()` and `.press(key)` wait for a navigation they start until the new
  page starts loading, not until it has loaded; the other actions, `page.keyboard.press`, and a navigation
  the page's script starts later, such as after a timer or a network request, are not waited for.
- Waits: `page.wait_for_selector(...)`, `page.wait_for_url(url)`, `page.wait_for_load_state(...)`,
  `locator.wait_for(...)`. `page.wait_for_url(url)` takes a URL string or glob.{pattern_clause}
  `wait_for_selector` and `locator.wait_for` keep polling while a navigation replaces the page, until the
  element matches or the timeout ends.
- DOM reads: `.text_content()`, `.inner_text()`, `.get_attribute(name)`, `.input_value()`, `.count()`,
  `.is_visible()`, `page.content()`, `page.evaluate(js)`, `page.title()`, and `page.url`. `.count()`
  and `.is_visible()` answer once, for the page present at the call: while a navigation replaces it,
  `.count()` raises `Execution context was destroyed` and `.is_visible()` returns False.
- Navigation: `page.goto(url)`, `page.go_back()`, `page.reload()`. Internal, private-network, and
  non-web destinations are refused.
- Frames: `page.frames`, `page.main_frame`, `page.frame_locator(css)`.
- {_TAINTED_PAGE_SENTENCE}
- Tabs and popups: each call starts on the browser's current tab.
  `await tabs()` lists open tabs; `await switch_tab(index)` makes that tab `page` for the rest of the call;
  `await click_and_wait_for_popup(selector)` clicks and returns the new tab's `index` and `url`.
- Downloads and files: `await click_and_download(selector)` clicks and returns `{{file_id, name, size}}`
  for the downloaded file; `await files.read(file_id)` returns its bytes; `await files.write(name, data)`
  stores text or bytes as a new file (at most 1 MiB of text or 768 KiB of bytes per call);
  `await files.upload(selector, [file_id, ...])` sets files on a file input (at most 50 MiB in total).
  Files belong to this chat turn.
- Saved credentials are not filled from here. Call `fill_credential_field` between calls to this tool,
  with the same `target`; every call starts on the tab that tool acts on.
- `await solve_captcha(page)` runs the platform CAPTCHA solver on the current `page`, as in a saved block,
  and raises when the CAPTCHA stays unsolved. A solve can take up to about two minutes, longer than the
  {DEFAULT_TIMEOUT_SECONDS:g}-second default `timeout_seconds`, and a call that times out mid-solve stops the interpreter. For a
  distorted-text image CAPTCHA, `await solve_captcha(page, image=<selector>, input=<selector>)` reads the
  image with the same OCR a saved block uses and types the text into the answer field, raising with
  nothing typed when no text is read. It requires image OCR enabled for the organization; otherwise it
  raises.
- `await search_web(query, max_results=10)` is the saved block's search helper: it calls the server-side
  search API, touches no tab, and returns the same result shape as the `search_web` tool.
- workbench-only, not valid in a saved block: `tabs`, `switch_tab`, `click_and_wait_for_popup`,
  `click_and_download`, and `files`. A saved block claims a download with
  `"""
        + DownloadClaimHelperContract().call
        + f"""`, which is not available here;
  `get_block_schema` for block type `code` returns its parameters.

Not available: imports, names starting with `_`, event listeners (`page.on`, `expect_*`), cookies,
request interception, and new browser contexts. Using one returns an error that says so.

Every result lists the browser operations the call sent, in order. A failed call returns the error,
the failing line, and the operations that already ran; nothing is retried. A call that exceeds
`timeout_seconds` (default {DEFAULT_TIMEOUT_SECONDS:g}, at most {MAX_TIMEOUT_SECONDS:g}) or is cancelled stops the interpreter; when an operation
reached the browser without a reply, the result names it and the page must be read again before
acting on its state. Every executed cell also returns an opaque `executed_source_reference` for the
exact submitted bytes and observed outcome. Save a cell you ran as a block by passing its reference
instead of retyping the code: `update_and_run_blocks` takes `executed_source_references` for a new
block, and `edit_block_and_run` takes `executed_source_reference` for an existing one. A reference
does not mean the code is correct, and the saved workflow run remains the final test. A top-level `return` ends the cell with
that value, exactly as it ends a saved CodeBlock, so a complete candidate can be written the way the
block should read and promoted unchanged.

Limits: code up to {MAX_CODE_CHARS:,} characters; `value` up to {MAX_VALUE_CHARS:,} characters of JSON and `stdout` up to 16 KB,
cut beyond that, so return or print a summary; the first 50 operations are listed; a chat turn holds at
most 32 files of 16 MB each."""
    )


TOOL_DESCRIPTION = render_browser_code_description(())

TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string", "description": "Python source to run in the persistent interpreter."},
        "timeout_seconds": {
            "type": "number",
            "exclusiveMinimum": 0,
            "maximum": MAX_TIMEOUT_SECONDS,
            "description": "Wall-clock limit for this call, in seconds.",
        },
        "fresh_namespace": {
            "type": "boolean",
            "description": "Start a new Python namespace for this complete candidate; the current browser remains.",
        },
        BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM,
    },
    "required": ["code"],
    "additionalProperties": False,
}

_EXECUTED_SOURCE_REFERENCE_PREFIX = "browser_code_source"


def _source_owner_fingerprint(ember_ctx: AgentContext) -> str:
    owner = f"{ember_ctx.organization_id}\0{ember_ctx.workflow_permanent_id}"
    return hashlib.sha256(owner.encode()).hexdigest()


def retain_executed_browser_code_source(
    ember_ctx: AgentContext,
    source: str,
    cell: BrowserCodeCellResult,
    *,
    browser_session_id: str | None,
    browser_session_generation: int,
    last_run_workflow_run_id: str | None = None,
) -> str:
    host = ember_ctx.browser_code_host
    owner_fingerprint = _source_owner_fingerprint(ember_ctx)
    reference = ":".join(
        (
            _EXECUTED_SOURCE_REFERENCE_PREFIX,
            owner_fingerprint,
            host.source_turn_token,
            str(browser_session_generation),
            uuid.uuid4().hex,
        )
    )
    host.executed_sources[reference] = ExecutedBrowserCodeSource(
        source=source,
        execution_ok=cell.ok,
        execution_error_code=cell.error_code,
        owner_fingerprint=owner_fingerprint,
        turn_token=host.source_turn_token,
        browser_session_id=browser_session_id,
        browser_session_generation=browser_session_generation,
        last_run_workflow_run_id=last_run_workflow_run_id,
    )
    return reference


def resolve_executed_browser_code_source(
    ember_ctx: AgentContext, reference: str
) -> ExecutedBrowserCodeSourceResolution:
    parts = reference.split(":")
    if len(parts) != 5 or parts[0] != _EXECUTED_SOURCE_REFERENCE_PREFIX:
        return ExecutedBrowserCodeSourceResolution(status="missing")
    _, owner_fingerprint, turn_token, generation, _nonce = parts
    host = ember_ctx.browser_code_host
    if owner_fingerprint != _source_owner_fingerprint(ember_ctx):
        return ExecutedBrowserCodeSourceResolution(status="wrong_owner")
    if turn_token != host.source_turn_token:
        return ExecutedBrowserCodeSourceResolution(status="wrong_turn")
    if reference in host.expired_source_references:
        return ExecutedBrowserCodeSourceResolution(status="expired")
    retained = host.executed_sources.get(reference)
    if retained is None:
        return ExecutedBrowserCodeSourceResolution(status="missing")
    if retained.owner_fingerprint != owner_fingerprint:
        return ExecutedBrowserCodeSourceResolution(status="wrong_owner")
    if retained.turn_token != turn_token:
        return ExecutedBrowserCodeSourceResolution(status="wrong_turn")
    if retained.last_run_workflow_run_id is not None:
        # A last-run cell is pinned to that run's browser, not the chat's, so it is checked against the
        # run it was pinned to; the chat's continuity generation does not apply to it.
        if ember_ctx.last_run_browser_workflow_run_id != retained.last_run_workflow_run_id:
            return ExecutedBrowserCodeSourceResolution(status="wrong_session")
        expected_generation = 0
        expected_session_id = ember_ctx.last_run_blocks_browser_session_id
    else:
        expected_generation = ember_ctx.browser_session_continuity_generation
        expected_session_id = effective_browser_session_id(ember_ctx)
    if generation != str(expected_generation) or retained.browser_session_generation != expected_generation:
        return ExecutedBrowserCodeSourceResolution(status="wrong_generation")
    if retained.browser_session_id != expected_session_id:
        return ExecutedBrowserCodeSourceResolution(status="wrong_session")
    return ExecutedBrowserCodeSourceResolution(
        status="valid",
        source=retained.source,
        execution_ok=retained.execution_ok,
        execution_error_code=retained.execution_error_code,
    )


def expire_executed_browser_code_sources(host: BrowserCodeHost) -> None:
    host.expired_source_references.update(host.executed_sources)
    host.executed_sources.clear()


def _timeout_seconds(value: object) -> float | None:
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        return None
    return float(value)


def _operation_fact(operation: BrowserCodeOperation) -> dict[str, Any]:
    status = "ok" if operation.succeeded else "failed" if operation.succeeded is False else "no_reply"
    fact: dict[str, Any] = {"operation": operation.operation, "status": status}
    if operation.selector:
        fact["selector"] = operation.selector
    if operation.error:
        fact["error"] = operation.error
    if operation.challenge:
        fact["challenge"] = operation.challenge
    return fact


async def _failed_goto_provider_refusal(
    cell: BrowserCodeCellResult, browser_session_id: str | None, since_wall: float
) -> str | None:
    if cell.ok or browser_session_id is None:
        return None
    failed_goto = next(
        (op for op in reversed(cell.operations) if op.operation == "goto" and op.succeeded is False),
        None,
    )
    if failed_goto is None or failed_goto.error is None:
        return None
    if not proxy_owns_nav_codes([driver_nav_error_code(failed_goto.error)]):
        return None
    return await provider_refusal_fact(
        browser_session_id=browser_session_id, url=failed_goto.target_url, since_wall=since_wall
    )


def _cell_payload(cell: BrowserCodeCellResult) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": cell.ok}
    # A page can push a URL of any length, and this one is copied into every result.
    if cell.current_url and len(cell.current_url) <= CURRENT_URL_MAX_CHARS:
        payload["current_url"] = cell.current_url
    if cell.ok and cell.value is not None:
        rendered = json.dumps(cell.value, default=str)
        if len(rendered) > MAX_VALUE_CHARS:
            LOG.info("ember_browser_code_value_truncated", value_chars=len(rendered), limit_chars=MAX_VALUE_CHARS)
            payload["value"] = rendered[:MAX_VALUE_CHARS]
            payload["value_truncated"] = (
                f"value was cut at {MAX_VALUE_CHARS} characters; return a smaller value or print a summary"
            )
        else:
            payload["value"] = cell.value
    if cell.stdout:
        payload["stdout"] = cell.stdout
    if cell.stdout_truncated:
        payload["stdout_truncated"] = True
    if not cell.ok:
        payload["error"] = cell.error
        payload["error_code"] = cell.error_code
        if cell.failing_line is not None:
            payload["failing_line"] = cell.failing_line
    payload["operations"] = [_operation_fact(operation) for operation in cell.operations]
    if cell.operations_omitted:
        payload["operations_omitted"] = cell.operations_omitted
    if cell.navigation_denied:
        payload["navigation_denied"] = NAVIGATION_DENIED_FACT
    if not cell.session_alive:
        payload["session_ended"] = "the interpreter stopped; values and functions from earlier calls are gone"
    return payload


def _take_interruption_note(host: BrowserCodeHost) -> dict[str, Any]:
    notes: dict[str, Any] = {}
    unreturned = host.unreturned_cell
    if unreturned is not None:
        host.unreturned_cell = None
        payload = _cell_payload(unreturned)
        notes["previous_call_completed"] = {
            "state": "the previous run_browser_code call finished; its result was not returned",
            **{
                key: payload[key]
                for key in ("ok", "error_code", "current_url", "operations", "navigation_denied")
                if key in payload
            },
        }
    if host.page_state_restored_for_run:
        host.page_state_restored_for_run = False
        notes["page_state_undone"] = (
            "the headers and viewport size that earlier calls set were undone for a test run in this browser; page, "
            "locator, and frame objects from those calls no longer work, other values are kept"
        )
    if not host.interrupted:
        return notes
    operation = host.interrupted_operation
    host.interrupted = False
    host.interrupted_operation = None
    note: dict[str, Any] = {"state": "the previous run_browser_code call was cancelled and its interpreter stopped"}
    if operation is not None:
        note["last_operation"] = _operation_fact(operation)
        if operation.succeeded is None:
            note["page_after_call"] = "unknown: that operation reached the browser without a reply"
    notes["previous_call_interrupted"] = note
    return notes


async def _discard_session(host: BrowserCodeHost) -> None:
    session = host.session
    if session is None:
        return
    LOG.info("Ember browser code session closing", browser_code_session_id=session.session_id)
    try:
        await session.close()
    except asyncio.CancelledError:
        # Keep the session reachable so turn-final cleanup can retry an interrupted close.
        raise
    except Exception:
        LOG.warning(
            "Failed to close the ember browser code session",
            browser_code_session_id=session.session_id,
            exc_info=True,
        )
    if host.session is session:
        host.session = None
        host.page_state_changed = False


def _tab_is_gone(page: Page) -> bool:
    """A dropped connection makes a page read closed too, but then no page in its context reads open."""
    return page.is_closed() and any(not other.is_closed() for other in page.context.pages)


async def _discard_after_failed_restore(ember_ctx: AgentContext, page: Page, failure: Exception) -> bool:
    """Drop the session, and its browser when ``page`` may still have the headers or size that code set.
    Returns whether the browser was retired."""
    host = ember_ctx.browser_code_host
    changed, browser_session_id = host.page_state_changed, host.browser_session_id
    await _discard_session(host)
    if not changed or browser_session_id is None:
        return False
    if getattr(failure, "error_code", None) == PAGE_STATE_RESTORE_FAILED_ERROR_CODE or _tab_is_gone(page):
        return False
    refuse_browser_session(browser_session_id)
    await close_browser_session_quietly(ember_ctx.organization_id, browser_session_id)
    return True


async def _session_for_page(
    ember_ctx: AgentContext,
    page: Page,
    *,
    browser_session_id: str | None,
    generation: int,
    notes: dict[str, Any],
) -> BrowserCodeSession:
    host = ember_ctx.browser_code_host
    session = host.session
    if session is not None and host.browser_session_id != browser_session_id:
        # A rebind moves the interpreter to a tab, not to a different browser. The worker resolves tabs
        # against the browser session it was started with, so a replaced one has to reopen.
        await _discard_session(host)
        session = None
    if session is not None and (
        session.page is not page
        or (host.browser_session_id, host.browser_session_generation) != (browser_session_id, generation)
    ):
        previous_page = session.page
        try:
            await session.rebind(page)
        except BrowserCodeSessionUnavailableError as exc:
            await _discard_after_failed_restore(ember_ctx, previous_page, exc)
            raise
        host.page_state_changed = False
        notes["handles_invalidated"] = (
            "the browser tab or session changed; page, locator, and frame objects from earlier calls no longer "
            "work, other values are kept"
        )
    elif session is None:
        session = await app.AGENT_FUNCTION.open_ember_browser_code_session(
            page=page,
            lifetime_seconds=SESSION_LIFETIME_SECONDS,
            organization_id=ember_ctx.organization_id,
            chat_id=ember_ctx.workflow_permanent_id,
            turn_id=host.turn_key,
            browser_session_id=browser_session_id,
        )
        host.session = session
        LOG.info(
            "Ember browser code session opened",
            browser_code_session_id=session.session_id,
            organization_id=ember_ctx.organization_id,
            workflow_permanent_id=ember_ctx.workflow_permanent_id,
        )
        if host.sessions_opened:
            notes["session_restarted"] = "this call started a new interpreter; values from earlier calls are gone"
        host.sessions_opened += 1
    host.browser_session_id = browser_session_id
    host.browser_session_generation = generation
    return session


async def _run_cell(
    host: BrowserCodeHost, session: BrowserCodeSession, code: str, timeout: float, *, deny_pixels: bool = False
) -> BrowserCodeCellResult:
    try:
        return await session.run_cell(code, timeout_seconds=timeout, deny_pixels=deny_pixels)
    except asyncio.CancelledError:
        host.interrupted = True
        host.interrupted_operation = session.last_dispatched_operation()
        await asyncio.shield(_discard_session(host))
        raise


def _was_demonstrated(operation: BrowserCodeOperation) -> bool:
    """Whether this action left something the workbench can promote.

    A handle-backed locator has no selector, so nothing is recorded for it, and the evidence that
    follows must not then be credited to an interaction there is no saved form of.
    """
    return bool(operation.succeeded and operation.selector and operation.operation in DEMONSTRATED_OPERATIONS)


def _record_outcome(
    ember_ctx: AgentContext,
    cell: BrowserCodeCellResult,
    result: dict[str, Any],
    *,
    browser_session_id: str | None,
    generation: int,
) -> None:
    _record_browser_call_outcome(
        ember_ctx,
        _browser_call_outcome_from_mapping(
            raw_tool_name=TOOL_NAME,
            source_browser_session_id=browser_session_id,
            source_browser_session_generation=generation,
            raw_result=result,
        ),
        call_path="model",
    )
    recorded = [operation for operation in cell.actions if _was_demonstrated(operation)]
    for operation in recorded:
        typed = operation.input_value or ""
        _record_scouted_interaction(
            ember_ctx,
            tool_name=f"{TOOL_NAME}.{operation.operation}",
            selector=operation.selector or "",
            source_url=operation.source_url,
            result_url=operation.result_url,
            input_id=f"input_{uuid.uuid4().hex}" if typed else "",
            input_value=typed,
            typed_length=len(typed),
        )
    if recorded:
        _mark_pending_browser_interaction_observation(
            ember_ctx, tool_name=f"{TOOL_NAME}.{recorded[-1].operation}", url=cell.current_url or ""
        )


async def run_browser_code(
    ember_ctx: AgentContext,
    code: object,
    timeout_seconds: object = None,
    fresh_namespace: bool = False,
    target: object = None,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "code": code,
        "timeout_seconds": timeout_seconds,
        "fresh_namespace": fresh_namespace,
        BROWSER_TARGET_PARAM_NAME: target,
    }

    def finish(result: dict[str, Any]) -> dict[str, Any]:
        source_reference = result.get("executed_source_reference")
        retained_reference = (
            source_reference
            if isinstance(source_reference, str) and source_reference in ember_ctx.browser_code_host.executed_sources
            else None
        )
        result_to_scrub = (
            {key: value for key, value in result.items() if key != "executed_source_reference"}
            if retained_reference is not None
            else result
        )
        scrubbed = scrub_model_facing_tool_result(ember_ctx, result_to_scrub)
        if retained_reference is not None and scrubbed and not is_redaction_withheld(scrubbed):
            # This server-generated capability is not derived from credential data. Scrubbing a coincidental
            # secret substring would corrupt the lookup key and make exact-source promotion impossible.
            scrubbed["executed_source_reference"] = retained_reference
        record_tool_step_result_for_ctx(ember_ctx, TOOL_NAME, arguments, scrubbed)
        return scrubbed

    authority_error = _authority_tool_error(ember_ctx, TOOL_NAME)
    if authority_error:
        return finish({"ok": False, "error": authority_error})
    if not isinstance(code, str) or not code.strip():
        return finish({"ok": False, "error": "code must be non-empty Python source."})
    if len(code) > MAX_CODE_CHARS:
        return finish({"ok": False, "error": f"code is limited to {MAX_CODE_CHARS} characters."})
    if not isinstance(fresh_namespace, bool):
        return finish({"ok": False, "error": "fresh_namespace must be true or false."})
    timeout = _timeout_seconds(timeout_seconds)
    if timeout is None:
        return finish(
            {"ok": False, "error": f"timeout_seconds must be a number above 0 and at most {MAX_TIMEOUT_SECONDS:g}."}
        )
    binding = resolve_browser_session_binding(ember_ctx, {BROWSER_TARGET_PARAM_NAME: target})
    if binding.unavailable_reason:
        return finish({"ok": False, "error": binding.unavailable_reason, **binding.provenance()})
    # The binding scopes everything below: preparation, the lease, the page lookup and the
    # interpreter all read the targeted browser rather than the chat's.
    with bound_call_browser_session(binding.session_id_override):
        return await _run_bound_cell(ember_ctx, code, timeout, finish, binding, fresh_namespace)


async def _run_bound_cell(
    ember_ctx: AgentContext,
    code: str,
    timeout: float,
    finish: Callable[[dict[str, Any]], dict[str, Any]],
    binding: BrowserSessionBinding,
    fresh_namespace: bool,
) -> dict[str, Any]:
    call_browser_session_id = binding.session_id_for(ember_ctx)
    err, continuity_result, _disposition = await _prepare_browser_session_for_dispatch(
        ember_ctx,
        tool_name=TOOL_NAME,
        call_path="model",
        observed_generation=ember_ctx.browser_session_continuity_generation,
    )
    session_failure = err if err is not None else continuity_result
    if session_failure is not None:
        return finish({**session_failure, **last_run_facts(ember_ctx, call_browser_session_id)})
    host = ember_ctx.browser_code_host
    # The same three, in the same order, as the direct credential fill takes. No cell fills a credential
    # any more, but that tool types into this browser between calls, and these are what stop a cell
    # driving the page while it does — which is what makes "every call starts on the tab that tool acts
    # on" a fact rather than the usual case.
    async with (
        ember_ctx.credential_fill_lock,
        browser_session_turn(ember_ctx),
        browser_evidence_commit_lock(ember_ctx),
        browser_session_recovery(ember_ctx),
    ):
        cell_started = time.monotonic()
        cell_started_wall = time.time()
        notes = _take_interruption_note(host)
        session_to_reset = host.session if fresh_namespace else None
        browser_session_id = effective_browser_session_id(ember_ctx)
        # The continuity generation counts re-establishments of the chat's own browser. A cell pinned to
        # another browser does not follow it, so a debug re-establishment must not rebind that cell's
        # interpreter; a real tab change there is still caught by the page identity check.
        generation = ember_ctx.browser_session_continuity_generation if binding.session_id_override is None else 0
        entered_browser = False
        try:
            # The lease is held for the whole cell so a browser retirement cancels it the way it cancels a
            # direct tool, instead of letting the cell act on a closing browser for up to its timeout.
            async with mcp_browser_context(ember_ctx, session_id_override=binding.session_id_override):
                entered_browser = True
                current_page, _browser_context = await get_page(session_id=browser_session_id)
                session = await _session_for_page(
                    ember_ctx,
                    current_page.page,
                    browser_session_id=browser_session_id,
                    generation=generation,
                    notes=notes,
                )
                # Replacing the browser opens a new interpreter in _session_for_page. It already has
                # a fresh namespace, so only reset the exact session that existed when this call began.
                if session_to_reset is not None and session is session_to_reset:
                    try:
                        await session.reset_namespace()
                    except asyncio.CancelledError:
                        host.interrupted = True
                        # Reset dispatches no browser operation. Reusing the prior cell's last operation here
                        # would report that already-completed effect as part of this cancelled call.
                        host.interrupted_operation = None
                        await asyncio.shield(_discard_session(host))
                        raise
                    except BrowserCodeSessionUnavailableError as exc:
                        if exc.error_code == "session_lost":
                            await _discard_after_failed_restore(ember_ctx, session.page, exc)
                        else:
                            # The worker answered, so the page was restored or its browser is already retired.
                            await _discard_session(host)
                        raise
                    host.page_state_changed = False
                if fresh_namespace:
                    notes["fresh_namespace"] = "this call started a new interpreter; earlier Python values are absent"
                # Scrubbing works on values returned to the model; a screenshot, script or fetch can carry
                # what a secret-carrying run left on the page somewhere else, so code cannot use those here.
                pixels_denied = browser_session_id in ember_ctx.secret_run_browser_session_ids
                cell = await _run_cell(host, session, code, timeout, deny_pixels=pixels_denied)
                if cell.operations_omitted or any(op.operation in PAGE_STATE_OPERATIONS for op in cell.operations):
                    host.page_state_changed = True
        except BrowserCodeSessionUnavailableError as exc:
            if exc.session_ended:
                if entered_browser:
                    withdraw_frame_captured_before(ember_ctx, cell_started)
                # Dropped now, or the next call is spent rediscovering that the session is over, and only
                # the call after that reopens one.
                await _discard_session(host)
            refusal: dict[str, Any] = {"ok": False, "error": str(exc), "error_code": exc.error_code, **notes}
            facts = {
                "retry_after_seconds": exc.retry_after_seconds,
                "waited_seconds": exc.waited_seconds,
                "lane_live_workers": exc.lane_live_workers,
                "lane_backlog_count": exc.lane_backlog_count,
            }
            refusal.update({key: value for key, value in facts.items() if value is not None})
            return finish(refusal)
        except (EmberBrowserGenerationRetired, EmberBrowserSessionUnavailable) as exc:
            if entered_browser:
                withdraw_frame_captured_before(ember_ctx, cell_started)
            disposition = await _browser_session_error_disposition(
                ember_ctx, exc, tool_name=TOOL_NAME, call_path="model"
            )
            return finish(
                {
                    **_browser_session_loss_result(
                        dict(notes),
                        disposition=disposition,
                        deadline_expired=ember_ctx.browser_session_continuity_deadline_expired,
                        acquisition_failure=ember_ctx.browser_session_continuity_acquisition_failure,
                    ),
                    **last_run_facts(ember_ctx, call_browser_session_id),
                }
            )
        except Exception as exc:
            if entered_browser:
                raise
            # Only a classified error's message has been through CDP-endpoint redaction; an
            # unclassified one is named by type, and its text stays in the log.
            detail = (str(exc).rstrip(".") if isinstance(exc, BrowserAutomationError) else "") or type(exc).__name__
            LOG.warning(
                "Browser-code cell could not enter its browser",
                browser_session_id=call_browser_session_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return finish(
                {
                    "ok": False,
                    "error": (
                        f"{TOOL_NAME} could not reach its browser: {detail}. "
                        "The cell was never sent to the browser, so it had no effect."
                    ),
                    "browser_session_id": call_browser_session_id,
                    **binding.provenance(),
                    **notes,
                    **last_run_facts(ember_ctx, call_browser_session_id),
                }
            )
        source_reference = retain_executed_browser_code_source(
            ember_ctx,
            code,
            cell,
            browser_session_id=browser_session_id,
            browser_session_generation=generation,
            last_run_workflow_run_id=binding.workflow_run_id if binding.session_id_override is not None else None,
        )
        if cell.interpreter_restarted:
            # The host this call holds is unchanged, so a restart on the far side is invisible here
            # unless it is said. Claiming a continuity the interpreter cannot honour is the failure.
            notes["session_restarted"] = "this call started a new interpreter; values from earlier calls are gone"
        if cell.handles_invalidated:
            # A move this side asked for inside the call — after dropping a tab report it could not
            # confirm — drops the cell's handles the same as one the model asked for, and is said the same way.
            notes.setdefault(
                "handles_invalidated",
                "the browser tab or session changed; page, locator, and frame objects from earlier calls no longer "
                "work, other values are kept",
            )
        if not cell.session_alive:
            # A session that ended under the cell can return a result with no operations at all — a
            # fallback written over one that had landed. The session still knows what last reached the
            # browser; said now, before it is discarded, or the model retries an action that happened.
            last = session.last_dispatched_operation()
            if last is not None and not cell.operations:
                ended: dict[str, Any] = {"last_operation": _operation_fact(last)}
                if last.succeeded is None:
                    ended["page_after_call"] = "unknown: that operation reached the browser without a reply"
                notes["session_ended_during_call"] = ended
        payload = _cell_payload(cell)
        provider_refusal = await _failed_goto_provider_refusal(cell, browser_session_id, cell_started_wall)
        if provider_refusal is not None and payload.get("error"):
            payload["error"] = f"{payload['error']} {provider_refusal}"
        try:
            result = finish({**payload, "executed_source_reference": source_reference, **notes, **binding.provenance()})
            _record_outcome(ember_ctx, cell, result, browser_session_id=browser_session_id, generation=generation)
            try:
                await _stage_cell_frame(
                    ember_ctx,
                    cell,
                    session,
                    browser_session_id=browser_session_id,
                    session_id_override=binding.session_id_override,
                    cell_started=cell_started,
                )
            finally:
                if not cell.session_alive:
                    await asyncio.shield(_discard_session(host))
        except asyncio.CancelledError:
            host.unreturned_cell = cell
            raise
        return result


async def _stage_cell_frame(
    ember_ctx: AgentContext,
    cell: BrowserCodeCellResult,
    session: BrowserCodeSession,
    *,
    browser_session_id: str | None,
    session_id_override: str | None,
    cell_started: float,
) -> None:
    started = time.monotonic()
    staged = False
    reason = "cancelled"
    try:
        # A session that ended under the cell, as a timeout ends it, can still have confirmed the tab it left.
        page = session.confirmed_page
        if page is None:
            reason = "tab_unconfirmed" if cell.session_alive else "session_ended"
        elif ember_ctx.codeblock_redaction_parameters:
            reason = "self_heal"
        elif not ember_ctx.supports_vision:
            reason = "no_vision"
        else:
            try:
                # A fresh lease, so a browser retired after the cell stops the capture instead of shooting a
                # closing tab.
                async with mcp_browser_context(ember_ctx, session_id_override=session_id_override):
                    # Checked here, not before the cell: a secret can reach this browser while the cell runs.
                    if browser_session_id in ember_ctx.secret_run_browser_session_ids:
                        reason = "secret_run"
                    elif page not in (await resolve_browser(session_id=browser_session_id))[0].pages:
                        # The browser was replaced before this lease; its old tab can still answer a screenshot.
                        reason = "browser_retired"
                    else:
                        frame = await _take_viewport_frame(
                            ember_ctx, timeout_seconds=_DISCOVERY_PER_CALL_TIMEOUT_SECONDS, page=page
                        )
                        if frame is None:
                            reason = "screenshot_failed"
                        else:
                            staged = await _capture_post_interaction_screenshot(
                                ember_ctx, source_tool=TOOL_NAME, captured_url=cell.current_url, frame=frame
                            )
                            reason = "staged" if staged else "not_staged"
            except (EmberBrowserGenerationRetired, EmberBrowserSessionUnavailable):
                reason = "browser_retired"
            except Exception as exc:
                # The cell has already acted on the page; a failed picture must not turn its result into an error.
                reason = f"capture_error:{type(exc).__name__}"
    finally:
        # Otherwise a frame from before this cell would reach the model as if this cell had produced it.
        withdrawn = None if staged else withdraw_frame_captured_before(ember_ctx, cell_started)
        with contained_effect("record browser-code cell frame", tool_name=TOOL_NAME):
            entry = pending_screenshot_entry(ember_ctx) if staged else None
            LOG.info(
                "ember_browser_code_cell_frame",
                staged=staged,
                reason=reason,
                tool_call_id=capturing_tool_call_id(),
                capture_id=entry.capture_id if entry else None,
                capture_event_id=entry.capture_event_id if entry else None,
                withdrawn_capture_id=withdrawn.capture_id if withdrawn else None,
                capture_ms=round((time.monotonic() - started) * 1000),
            )


async def restore_page_state_before_run(ember_ctx: AgentContext, browser_session_id: str | None) -> str | None:
    """Undo the headers and viewport size that code set, so a run in the same browser starts from the page's own.
    Returns why the run must not start when they could not be undone."""
    host = ember_ctx.browser_code_host
    if browser_session_id is None or host.session is None:
        return None
    async with browser_session_lock(ember_ctx, session_id=browser_session_id):
        session = host.session
        if session is None or not host.page_state_changed or host.browser_session_id != browser_session_id:
            return None
        page = session.page
        if _tab_is_gone(page):
            return None
        try:
            await session.rebind(page)
        except Exception as exc:
            browser_retired = await _discard_after_failed_restore(ember_ctx, page, exc)
            LOG.warning(
                "Browser code page state was not restored before a run, so the run was refused",
                browser_session_id=browser_session_id,
                browser_retired=browser_retired,
                exc_info=True,
            )
            return (
                "The test was not started: code that ran earlier in this browser had changed the page's headers or "
                "viewport size, and they could not be put back. "
                + (
                    "That browser is no longer used."
                    if browser_retired
                    else "That tab was closed; its browser is still open."
                )
            )
        host.page_state_changed = False
        host.page_state_restored_for_run = True
        return None


async def close_browser_code_session(ember_ctx: AgentContext) -> None:
    host = ember_ctx.browser_code_host
    try:
        await _discard_session(host)
    finally:
        expire_executed_browser_code_sources(host)


async def _run_browser_code_invoke(ctx: RunContextWrapper, arguments: str) -> str:
    try:
        parsed = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    result = await run_browser_code(
        ctx.context,
        parsed.get("code"),
        parsed.get("timeout_seconds"),
        parsed.get("fresh_namespace", False),
        parsed.get(BROWSER_TARGET_PARAM_NAME),
    )
    return json.dumps(result, default=str)


run_browser_code_tool = FunctionTool(
    name=TOOL_NAME,
    description=TOOL_DESCRIPTION,
    params_json_schema=TOOL_SCHEMA,
    on_invoke_tool=reporting_withheld_browser(_run_browser_code_invoke),
    strict_json_schema=False,
)
