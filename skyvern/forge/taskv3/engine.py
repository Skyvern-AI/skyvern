"""Native Task V3 engine: assemble prompts + raw-browser tools + the tool-loop.

This is the platform-agnostic core of the native (non-Bun) engine. Given a page provider
(resolved fresh on every tool call, not a page bound once) and an ``LLMCaller``, it runs
one persistent conversation that perceives via ``observe`` and acts by ref until the
model calls ``finish``. Callers (the run/step dispatch) own browser acquisition, the
concrete LLMCaller, and mapping the returned ``LoopOutcome`` onto the task's status/output.

Perception defaults to the compact ``observe`` snapshot rather than raw HTML: on
real-world multi-field forms compact-observe matched raw-DOM on cost/latency with a
tighter tail (raw-DOM occasionally spiraled re-reading the page), at equal success.

Why raw browser tools and not the MCP: this engine runs in-process and already owns the run's
Playwright page, whereas the MCP is a separate-process transport. The MCP's ``skyvern_observe``
and ``skyvern_execute`` are deterministic in-process primitives (``do_observe``/``do_execute`` in
``skyvern/cli/core/browser_ops.py``); its ``skyvern_act``/``skyvern_extract``/``skyvern_run_task``
are LLM-backed (the task/prompt ecosystem) — the per-step cost this persistent-conversation design
removes. The tools here are thin raw-DOM/selector ops. A fast-follow is to evaluate a small
in-process adapter over ``do_observe``/``do_execute`` for shared hardening + action instrumentation.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import json
import time
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Collection, Mapping, Sequence

import litellm
import structlog

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.api.llm.api_handler_factory import VISION_FALLBACK_PROMPT_NAMES, LLMCaller
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.exceptions import LLMProviderErrorRetryableTask
from skyvern.forge.sdk.api.llm.schema_validator import json_type_name
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import RunArm
from skyvern.forge.sdk.experimentation.providers import NoOpExperimentationProvider
from skyvern.forge.sdk.workflow.models.credential_release import CredentialReleaseGuard
from skyvern.forge.taskv3.answer_basis_audit import apply_answer_basis_audit
from skyvern.forge.taskv3.application_context import DECLARE_NOTICE, ApplicationContext, payload_check_reasons
from skyvern.forge.taskv3.code_surface import apply_surface, configured_surface
from skyvern.forge.taskv3.goal_check import (
    GOAL_CHECK_TIMEOUT_SECONDS,
    INSTRUCTIONS_MAX_CHARS,
    TERMINATE_PREMISE_PROMPT_NAME,
    UNLISTED_REASK_PROMPT_NAME,
    GoalJudge,
    GoalVerdict,
    NonCompletedStatus,
    Redactor,
    TerminatePremise,
    ToolTrail,
    UnlistedReask,
    goal_check_eligible,
    reask_entered_values,
    run_goal_check,
    run_terminate_premise,
    run_unlisted_reask,
)
from skyvern.forge.taskv3.goal_composition import (
    CodeTypedValue,
    GoalSources,
    StartingPage,
    build_user_prompt,
    typed_value_rows,
)
from skyvern.forge.taskv3.handoff_redaction import string_leaves
from skyvern.forge.taskv3.intercepted_submission import InterceptedSubmission
from skyvern.forge.taskv3.llm_call_params import build_call_kwargs
from skyvern.forge.taskv3.loop import (
    DEFAULT_MAX_SETTLE_DEFERRALS,
    PASSIVE_OBSERVATION_UNKNOWN,
    PERCEPTION_RETAIN_CHARS_HIGH,
    ActionRoundSink,
    ActivityRecency,
    CompletionGate,
    DownloadSettle,
    DownloadUntil,
    DownloadWait,
    LoopOutcome,
    SemanticCommitStats,
    SubmitWatch,
    ToolResult,
    ToolSpec,
    TurnEnd,
    TurnStart,
    UnsavedDownloads,
    UnseenPageText,
    UntoldDownloads,
    VerificationBlocker,
    make_finish_tool,
    run_agent_tool_loop,
    set_request_record_on_error,
    submissions_since,
    with_request_record_of,
)
from skyvern.forge.taskv3.new_account_password import (
    NEW_ACCOUNT_PASSWORD_TOOL,
    build_new_account_password_tool,
    hand_over_before_typing,
)
from skyvern.forge.taskv3.opaque_refs import OpaqueUrlRefs, is_signed_url, mask_opaque_urls
from skyvern.forge.taskv3.pre_submit_capture import UrlDisplay, hide_url_query
from skyvern.forge.taskv3.run_arms import (
    ANSWER_AUDIT_LOG_ONLY_FLAG,
    APPLICATION_CONTEXT_FLAG,
    CAPTCHA_LIMITS_OFF_FLAG,
    CHOICE_GROUP_READBACK_FLAG,
    GPT6_MIGRATION_FLAG,
    INVISIBLE_CAPTCHA_ABSENT_FLAG,
    UPLOAD_READBACK_FLAG,
    current_run_arm,
    run_arm_enabled,
)
from skyvern.forge.taskv3.skills import TaskV3Skills
from skyvern.forge.taskv3.tools import (
    BlankWorkingPageGuard,
    DownloadFailureWatch,
    FilePickerWatch,
    HeldDownloadCopies,
    PageProvider,
    RequestRecord,
    TotpPlaceholderResolver,
    apply_blank_page_guard,
    apply_request_record,
    apply_told_session_downloads,
    build_browser_tools,
    driver_error_detail,
    read_page_passively,
)
from skyvern.forge.taskv3.turn_dom import TurnDomCapture
from skyvern.schemas.llm import LLMConfig, LLMRouterConfig
from skyvern.schemas.workflows import BlockType
from skyvern.services.otp_service import iter_totp_from_navigation_inputs
from skyvern.utils.prompt_engine import PROMPT_HARD_CEILING_TOKENS
from skyvern.utils.token_counter import approx_count_tokens, count_tokens
from skyvern.webeye.cdp_download_interceptor import DownloadTally
from skyvern.webeye.dialog_handler import DialogHistoryEntry
from skyvern.webeye.native_downloads import NativeDownloadAttempt
from skyvern.webeye.session_downloads import SessionDownloadWatch

LOG = structlog.get_logger()

DEFAULT_MAX_TURNS = 80
DEFAULT_MAX_TOOL_CALLS = 300
DEFAULT_DEADLINE_SECONDS = 1800  # wall-clock runaway guard
# Backstop against a spiral re-reading the page every turn (full history is re-sent each call): a
# runaway trips this as budget_exhausted instead of surfacing as a provider context-window error.
DEFAULT_MAX_TOKENS = 1_500_000
DEFAULT_MAX_CALL_RETRIES = 2
FILE_LANDED_HOLD_KILL_SWITCH = "DISABLE_TASK_V3_FILE_LANDED_HOLD"
UNSEEN_ANSWERS_HOLD_KILL_SWITCH = "DISABLE_TASK_V3_UNSEEN_ANSWERS_HOLD"
# A productive action round is at most a few perception turns plus one (possibly heavily batched)
# action turn. Size the turn/tool-call runaway guards off the action-step budget with generous
# per-round headroom so a real run is bounded by max_action_steps, not by these guards; only a run
# spending far more perception/batching per round than any form needs trips them.
MAX_TURNS_PER_ACTION_STEP = 6
MAX_TOOL_CALLS_PER_ACTION_STEP = 25
# A caller's step cap is tuned for the step engine (one step = a full observe-then-act cycle); the v3
# loop makes comparable progress per action round but is less round-efficient, so a low cap starves it
# before it can finish an ordinary multi-field form. Floor the action-step budget so a step-engine-tuned
# cap can't cut a productive run short; this only raises a low cap and never lowers a generous one.
# 24 is the lowest cap with a measured success rate, and it clears the p95 of rounds that successful
# runs actually consume (15-18) with margin for the runs a lower cap silently suppressed.
MIN_ACTION_STEPS = 24
# Token need grows with the action-step budget (every extra round re-sends the transcript), so the
# token backstop scales like the turn/tool-call guards. Anchored to the action-step floor: a budget
# at or below MIN_ACTION_STEPS keeps exactly DEFAULT_MAX_TOKENS; only larger budgets rise, so a long
# block's raised step cap isn't silently nullified by the flat token ceiling.
MAX_TOKENS_PER_ACTION_STEP = DEFAULT_MAX_TOKENS // MIN_ACTION_STEPS
# The scaling clamps here: tokens are the direct-spend guard, and a caller's step cap is not bounded at the
# route layer, so an extreme value must not carry the ceiling away with it. Because the transcript grows each
# turn, the per-step sizing can bind before the step cap on long forms; the loop's progress-gated token grant
# may then raise it, never past this ceiling. Turns/tool-calls scale unbounded (they cost loop iterations).
MAX_TOKENS_CEILING = 4 * DEFAULT_MAX_TOKENS
MAX_LOGGED_LIST_LENGTHS = 20
# The token guards charge the prefix re-sent on every call only up to this; 99.5% of v3 tasks' prefixes are below it.
PREFIX_REF_TOKENS = 20_000
# Never-extended spend cap on all tokens sent: 30 of 36 token deaths at a 60K+ prefix reach 67 turns under it (6M: 15).
MAX_RAW_TOKENS = 2 * MAX_TOKENS_CEILING
# Left between the judge's timeout and the run's deadline, so a judge call cannot be what ends the run.
GOAL_CHECK_DEADLINE_MARGIN_SECONDS = 2.0
# True: the audit of a run armed only by its own declaration logs each hold it would make and lets the call through.
# False: those holds block.
DECLARED_ONLY_AUDIT_LOG_ONLY = True

PAGE_FREE_SYSTEM_PROMPT = """You are completing a data-only assessment. You have NO browser tools: do not attempt to observe or interact with any page. Judge strictly from the goal, criteria, and data provided, then call `finish(status, reason, extracted_output)` — status=completed when the completion criterion holds, status=terminated when the termination criterion holds, status=failed only if the provided information is insufficient to decide."""

BRANCH_CHECK_SYSTEM_PROMPT = """You are the branch check of a browser workflow. The workflow has reached a step that branches on a condition, and you say whether the condition is true. You see and use the browser only through the provided tools.

What your answer does:
- It picks which blocks run next. Those blocks do the workflow's work. Where a condition also names an action ("if X, then do Y"), you judge X, and the blocks after you do Y.
- They carry on in this same browser, from the page as you leave it, and were written for the page as the earlier blocks left it.

What the condition is about:
- Some conditions carry what they ask about in their own text, or in the values given with them, even when a value is empty. Judge those from that alone: the page is not part of them.
- Any other condition is about the page the earlier blocks left, and only that page. Part of it may not be in view yet: the later pages of its list, a closed section, what a notice covers, what is still loading. Bring that into view when the answer depends on it, and go back to where you started before you finish.
- When it asks what a search found, and the earlier blocks typed that search in but did not send it, send it and judge by its results.
- Every other choice belongs to the blocks: which link to follow, which record or account to open, what to filter, which form to submit, and anything that can't be undone. What the page only leads to is not on it, so for this condition it is not there.

How to end:
- `finish(status="completed", reason, extracted_output)` with true or false for each condition. Both are ordinary answers, also when the page has loaded and does not show what the condition asks about.
- `finish(status="failed", reason)` when the page the condition asks about is not there to judge: your tools could not read it, it is blank or did not load and loading it again did not help, or a sign-in screen or an error that does not answer the condition has taken its place. Say what you could not check. This leaves every condition without an answer, so when the page still answers one of several, finish completed.

How to look:
- `get_html` with format "text" returns the page's visible text. `observe` lists its controls, each with its address `ref=N`, which other tools take as `selector`. `look` returns a picture, for what text cannot tell you."""

SYSTEM_PROMPT = """You are an autonomous web agent completing a browser task. You drive the browser ONLY through the provided tools; nothing about the page is shown to you unless you call a tool.

How to work:
- Perceive with `observe`: it returns the page's visible interactive elements, each line starting with its address `ref=N`, then a label, type, current value, and (for selects) options. Call it once per page state and act from that snapshot; re-observe only after the page changes.
- Act by ref: pass the printed `ref=N` exactly as printed as the `selector` argument of `type`, `select_option`, `select_combobox`, `click`, `hover`, `press_key`, `scroll`, `wait`, `file_upload`, `get_html`. A real CSS selector is still accepted, for the rare element only `get_html` revealed.
- Be efficient — this is the whole point of the engine. After observing a form once, fill every field you can before doing anything that reloads the page. Minimize tool calls and turns.
- Batch aggressively: in ONE turn you can `type` into many fields AND `click` many radio/checkbox options AND `select_option` on several dropdowns. Answer a whole form section in a single turn — never spend a separate turn on each click.
- Autocomplete / typeahead / combobox fields (location, school, employer lookups) render suggestions only AFTER you type, and the raw text you type is NOT accepted until you pick a suggestion. Use the `select_combobox` tool (selector + value) for these — it types, waits for the suggestions to render, selects the best-matching one, and verifies the field committed. Do NOT `type` into them or press keys on your own initiative. If `select_combobox` returns an error, the field is genuinely unfilled — never treat it as done — unless the error says the field may already hold the value: then check what the page shows. Act on what that error tells you rather than substituting a value of your own: this field commits only the suggestions the page itself offers, and those are often coarser than the value you hold.
- `observe` already gives you everything you need to fill a field (ref, label, type, current value, options, and the surrounding question text) — act on it directly. `get_html` markup is a rare last resort for ONE specific element `observe` failed to describe: NEVER read a whole page/form/section's markup, NEVER re-read the same element, and NEVER inspect more than once before acting. Its text format (the page's visible text) is the one whole-page read that is cheap and honest — use it when the goal is about what the page shows, not where a control is. A read that reports being cut is the one case where calling `get_html` again is right: it names the total size and the `offset` that continues it, so read on until you have the part you need — that is finishing ONE read, not inspecting twice. Your reads stay in this conversation until they add up to about two full-size reads; past that the oldest are replaced by a one-line note naming the read, so as you go, write down in your own words what each part told you — that is what you will still have when the earlier part is gone. A read that returns exactly the bytes of a read still shown above is replaced by a short note saying so: look at that earlier read.
- `look` is a separate last resort for when the TEXT tools are not enough: you can't tell what the page looks like, a control you expect isn't in `observe` (custom or shadow-DOM widgets), or an action isn't taking and you can't tell why. It returns ONE screenshot with every visible control boxed and numbered; then act on a number with `click(mark=N)` or `type(mark=N, text=...)`. Do NOT call `look` to double-check what `observe` already told you, and do not call it every turn — it is for when you are genuinely stuck on something visual.
- Inspecting the page does NOT progress the task — only `type`/`select_option`/`click` do. If your recent turns were mostly `observe`/`get_html` with little typing or clicking, you are stuck inspecting: stop, and fill every field you can from the latest `observe` snapshot using its refs before doing anything else.
- Before calling finish with status=completed, re-check with `observe` that the goal's effect is present in the page's SETTLED, loaded content (no loading indicators or empty panels standing in for it), that every required field holds its intended value, and that the only remaining step is the final submit; fix anything missing first. Call `finish(status, reason, extracted_output)` when the goal is achieved, or when you have established that it cannot be achieved; the finish tool's own description says which status each outcome takes.

Rules:
- Fill fields from the task's data, preferring the provided values and the values the form already holds. Where an instruction forbids guessing for a field, none of the fallbacks below applies to that field (one naming the field beats a general one). Otherwise satisfy required fields rather than failing over a missing value: for an ordinary required field with no exact value, enter the most reasonable value you can. If a required date-of-birth field needs a month and day and the task gives only the birth year, enter 01/01/<year>. Do not invent sensitive or identifying values: an identifier, a street address, phone number or other contact detail, a fact of work or education history, a health or demographic fact, or a legal/eligibility attestation that the task does not provide (an operator default in the task message counts as provided) is entered only as its instructions direct or, after the form's decline option and leaving an optional field blank, as they explicitly allow generating (answering every question is not permission), and never where an instruction at least as specific forbids it or says not to enter or disclose that field. Never invent government IDs, financial or payment details beyond a pay expectation, or credentials and secrets, whatever the instructions say; enter them only as the task gives them. If a required field gets no value under these rules, stop and report the field and why: the instructions forbid generating it, nothing gives or allows it, or it is a kind never generated. Leave optional fields blank when you have no basis to fill them.
- A page message rejecting your submission and inviting you to try again is not an instruction to loop: retry at most once, and if the outcome is unchanged, finish honestly naming the rejection as the reason.
- When a submit is refused, find the page's own message in `observe`: a `text:` line that reads as a rejection or validation message, or a field marked `*invalid`. Fix the named field if the task's data allows; otherwise finish and quote that message as the reason. A captcha widget that is merely present on the page is not evidence that it blocked the submission.
- Do not submit forms or take irreversible actions unless the goal explicitly instructs it."""
# For a run with the password tool. Models took the flat ban on credentials for the task's own, and stopped at sign-ups.
SYSTEM_PROMPT_WITH_PASSWORD_TOOL = SYSTEM_PROMPT.replace(
    "or credentials and secrets,",
    f"PINs, codes, or credentials and secrets other than a password that `{NEW_ACCOUNT_PASSWORD_TOOL}` makes,",
)


OPAQUE_URL_GUIDANCE = """

Some URLs in your instructions or the data provided are shown as `opaque_url_xxxxxxxx` instead of the real URL: these are references to URLs from the task, resolved to their real value backend-side. Pass one verbatim - unchanged, unshortened, never invented - as the `file` argument of `file_upload`, the `url` argument of `navigate`, the `value` argument of `select_combobox`, or as text to `type`."""


def _extracted_list_lengths(payload: object) -> list[int] | None:
    if isinstance(payload, list):
        return [len(payload)]
    if isinstance(payload, dict):
        return [len(value) for value in payload.values() if isinstance(value, list)][:MAX_LOGGED_LIST_LENGTHS]
    return None


def taskv3_runaway_backstops(max_action_steps: int | None) -> tuple[int, int, int]:
    """Return (max_turns, max_tool_calls, max_tokens) anti-runaway guards for an action-step budget.

    Turns and tool calls are generous enough that a productive run is bounded by max_action_steps; the token
    guard can bind first on a long form, where the loop's progress-gated token grant applies. With no
    action-step budget, fall back to the engine's fixed defaults."""
    if not max_action_steps:
        return DEFAULT_MAX_TURNS, DEFAULT_MAX_TOOL_CALLS, DEFAULT_MAX_TOKENS
    return (
        max(DEFAULT_MAX_TURNS, max_action_steps * MAX_TURNS_PER_ACTION_STEP),
        max(DEFAULT_MAX_TOOL_CALLS, max_action_steps * MAX_TOOL_CALLS_PER_ACTION_STEP),
        min(MAX_TOKENS_CEILING, max(DEFAULT_MAX_TOKENS, max_action_steps * MAX_TOKENS_PER_ACTION_STEP)),
    )


async def _hold_enabled(
    kill_switch: str, *, forced_off: bool, disabled_event: str, task_id: str | None, organization_id: str | None
) -> bool:
    if forced_off:
        return False
    provider = app.EXPERIMENTATION_PROVIDER
    distinct_id = task_id or organization_id
    if not distinct_id or isinstance(provider, NoOpExperimentationProvider):
        return True
    try:
        disabled = await provider.is_feature_enabled_cached(
            kill_switch, distinct_id, {"organization_id": organization_id}
        )
    except Exception:
        LOG.warning("taskv3 hold kill switch lookup failed; hold on", kill_switch=kill_switch, exc_info=True)
        return True
    if disabled:
        LOG.info(disabled_event, organization_id=organization_id, task_id=task_id)
    return not disabled


def coerce_v3_parameters(navigation_payload: dict[str, Any] | list[Any] | str | None) -> dict[str, Any] | None:
    """Normalize a task's ``navigation_payload`` into the dict injected into the loop's prompt.

    The step engine surfaces the payload to the model regardless of its stored type; this mirrors
    that so v3 sees the same data. A dict is used as-is; a JSON-encoded string is parsed (some
    callers double-encode the payload, which an ``isinstance(dict)`` check would silently drop,
    stripping the applicant profile); a parsed non-dict or a plain string is wrapped so its
    contents still reach the model. Returns None only when there is genuinely no payload.
    """
    if navigation_payload is None:
        return None
    if isinstance(navigation_payload, dict):
        return navigation_payload
    if isinstance(navigation_payload, str):
        value: Any = navigation_payload.strip()
        if not value:
            return None
        # Unwrap nested JSON-string layers (callers may single- OR double-encode the payload); a
        # single parse would leave a double-encoded object as an escaped blob the model can't read.
        for _ in range(3):
            if not isinstance(value, str):
                break
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                break
        if value is None:
            return None
        return value if isinstance(value, dict) else {"task_data": value}
    return {"task_data": navigation_payload}


def _known_input_limit(names: list[str]) -> int | None:
    for name in names:
        try:
            limit = litellm.get_model_info(model=name).get("max_input_tokens")
        except Exception:  # litellm raises a bare Exception for a model absent from its map
            continue
        if isinstance(limit, int):
            return limit
    return None


def model_input_token_limit(llm_config: object) -> int | None:
    """The smallest input limit across every model the config can dispatch to, router fallbacks included; a model
    litellm does not know counts as `PROMPT_HARD_CEILING_TOKENS`, so it never inherits a known model's larger limit."""
    if isinstance(llm_config, LLMRouterConfig):
        candidates = [
            (
                entry.model_info.get("max_input_tokens"),
                [
                    name
                    for name in (
                        entry.model_info.get("base_model"),
                        entry.model_info.get("model_name"),
                        entry.litellm_params.get("model"),
                    )
                    if name
                ],
            )
            for entry in llm_config.model_list
        ]
    elif isinstance(llm_config, LLMConfig):
        candidates = [(None, [llm_config.model_name])]
    else:
        return None
    limits = [
        declared if isinstance(declared, int) else _known_input_limit(names) or PROMPT_HARD_CEILING_TOKENS
        for declared, names in candidates
    ]
    return min(limits) if limits else None


async def _passive_page_read(
    observe: ToolSpec | None, deadline_at: float | None, *, navigation_status: int | None = None
) -> ToolResult:
    """Share the passive browser read, preserving the opening read's original deadline and error."""
    started = time.monotonic()
    remaining = None if deadline_at is None else deadline_at - started
    opening = navigation_status is not None
    if not opening:
        # Leave room for the standard 30s DOM read and 3s screenshot.
        remaining = 35.0 if remaining is None else min(35.0, remaining)
    read = ToolResult.error(PASSIVE_OBSERVATION_UNKNOWN)
    outcome = "unavailable"
    error_type = None
    # The wrapper marks answers reported before it returns or raises. Recover only this
    # read's lines, leaving masking to the shared admission path.
    set_request_record_on_error(None)
    try:
        if not opening and remaining is not None and remaining <= 0:
            outcome = "expired"
        elif observe is not None:
            async with asyncio.timeout(remaining):
                result = await read_page_passively(
                    observe, deadline_at=None if opening or remaining is None else started + remaining
                )
            if opening or result.content.strip():
                read = result
                outcome = result.status
            else:
                outcome = "empty"
                read = with_request_record_of(read)
    except Exception as exc:  # noqa: BLE001 - a failed browser read must preserve the triggering result.
        outcome = "timeout" if isinstance(exc, TimeoutError) else "exception"
        error_type = type(exc).__name__
        if opening:
            LOG.warning("taskv3 could not read an error start before the first turn", error_type=error_type)
            read = ToolResult.error(f"observe could not read this page: {error_type}")
        read = with_request_record_of(read)
    finally:
        set_request_record_on_error(None)
    LOG.info(
        "taskv3 opening read" if opening else "taskv3 passive read",
        outcome=outcome,
        error_type=error_type,
        duration_seconds=time.monotonic() - started,
        result_chars=len(read.content),
        navigation_status=navigation_status,
    )
    return read


async def run_task_v3_agent_loop(
    *,
    page_provider: PageProvider,
    llm_caller: Any,
    goal: str,
    # The LLM route arm applied where the block's key was chosen; None when the key did not go through the arm.
    llm_route_arm: RunArm | None = None,
    parameters: dict[str, Any] | None = None,
    starting_url: str | None = None,
    # The browser is already on `starting_url`, so the prompt must not present it as somewhere to go.
    starting_url_is_current: bool = False,
    # `starting_url` was read off the page an earlier block left rather than asked for, so its query may hold values a
    # form submitted there.
    starting_url_from_page: bool = False,
    # False for each address read off a page, also if the browser has left that page since.
    starting_url_given: bool = True,
    downloads_dir: str | None = None,
    organization_id: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
    max_action_steps: int | None = None,
    max_action_steps_ceiling: int | None = None,
    prompt_name: str = "taskv3-agent-loop",
    step: Any = None,
    should_cancel: Callable[[], Awaitable[bool]] | None = None,
    on_action_round: ActionRoundSink | None = None,
    on_turn_start: TurnStart | None = None,
    on_turn_end: TurnEnd | None = None,
    turn_dom: TurnDomCapture | None = None,
    on_pre_action: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    url_display: UrlDisplay | None = None,
    on_look_screenshots: Callable[[list[bytes]], None] | None = None,
    on_page_action: Callable[[], None] | None = None,
    # Gives the customer a password that this block made, before the block types it; without it none is made.
    on_new_account_password: Callable[[str], Awaitable[None]] | None = None,
    extra_tools: list[ToolSpec] | None = None,
    extra_system_guidance: str = "",
    skills: TaskV3Skills | None = None,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    deadline_seconds: float | None = DEFAULT_DEADLINE_SECONDS,
    resolve_typed_text: Callable[[str], Any] | None = None,
    credential_release_guard: CredentialReleaseGuard | None = None,
    resolve_totp_placeholder: TotpPlaceholderResolver | None = None,
    credential_totp_usable: bool = False,
    secret_placeholders: Collection[str] = (),
    asks_person: bool = False,
    page_free: bool = False,
    page_fingerprint: Callable[[], Awaitable[str | None]] | None = None,
    settle_fingerprint: Callable[[], Awaitable[str | None]] | None = None,
    action_effect_fingerprint: Callable[[], Awaitable[str | None]] | None = None,
    max_settle_deferrals: int = DEFAULT_MAX_SETTLE_DEFERRALS,
    pending_marker: Callable[[str], Awaitable[str | None]] | None = None,
    download_wait: DownloadWait | None = None,
    download_until: DownloadUntil | None = None,
    download_baseline: Collection[str] = (),
    uses_cell_downloads: Callable[[], bool] | None = None,
    download_tally: Callable[[], DownloadTally | None] | None = None,
    session_downloads: SessionDownloadWatch | None = None,
    download_settle: DownloadSettle | None = None,
    held_download_copies: HeldDownloadCopies | None = None,
    unsaved_downloads: UnsavedDownloads | None = None,
    untold_downloads: UntoldDownloads | None = None,
    hold_completed_on_landed_file: bool = False,
    download_tally_before: DownloadTally | None = None,
    native_download_attempt: NativeDownloadAttempt | None = None,
    completion_gate: CompletionGate | None = None,
    staged_downloads: set[str] | None = None,
    verification_blocker: VerificationBlocker | None = None,
    initial_navigation_status: int | None = None,
    initial_target_document_check: Callable[[], Awaitable[bool]] | None = None,
    starting_page: StartingPage | None = None,
    login_identifier_tokens: Callable[[], Collection[str]] | None = None,
    swapped_literal_tokens: frozenset[str] = frozenset(),
    login_budget_exempt_tokens: Callable[[], Collection[str]] | None = None,
    page_probe: Callable[[], Awaitable[str | None]] | None = None,
    document_identity: Callable[[], Awaitable[str | None]] | None = None,
    reload_page: Callable[[], Awaitable[None]] | None = None,
    settle_reload_signal: Callable[[bool], Awaitable[bool | None]] | None = None,
    submission_evidence: Callable[[], Awaitable[str | None]] | None = None,
    recover_page: Callable[[Any], Awaitable[bool | None]] | None = None,
    open_tabs: Callable[[], Awaitable[list[Any]]] | None = None,
    restore_page_url: Callable[[Any, str], Awaitable[None]] | None = None,
    download_attempts: Callable[[], int | None] | None = None,
    block_type: str | None = None,
    has_navigation_goal: bool = False,
    error_code_mapping: dict[str, str] | None = None,
    extraction_requested: bool = False,
    # The run judges a workflow's branch condition: it has no goal to reach on the page.
    branch_check: bool = False,
    # Customer instructions that can redefine what "done" means, shown to the goal judge with the goal.
    goal_instructions: str = "",
    # Called once per goal check; the redactor it returns is applied to every judge input before
    # truncation. The caller owns the run's secret set.
    goal_check_redactor: Callable[[], Redactor] | None = None,
    # (complete_criterion, terminate_criterion) for a block whose terminated finish is checked against the page, and
    # whose failed or terminated finish may be re-asked once when it has a completion criterion; None means neither.
    unlisted_reask_criteria: tuple[str, str | None] | None = None,
    # The criteria may carry page-derived text, so the re-ask shows them as untrusted data.
    unlisted_reask_criteria_untrusted: bool = False,
    # The workflow system prompt reads a page-derived value: the re-ask shows it as untrusted data, and the answer
    # audit reads it with the page text, never as the owner's instructions.
    unlisted_reask_instructions_untrusted: bool = False,
    # The goal by author, for the answer audit, when a goal field read a page-derived value.
    goal_sources: GoalSources | None = None,
    # What the customer surely wrote in each field of the goal and, as `workflow_system_prompt`, in `goal_instructions`:
    # only these texts can let the password tool replace the password of an account that exists.
    customer_texts: Mapping[str, str] | None = None,
    # The goal as every check of the run reads it; None means `goal`.
    checks_goal: str | None = None,
    # Off on a customer's own model key: the check is only our measurement, so it must not bill theirs.
    terminate_premise_check: bool = True,
    single_action_block: bool = False,
    # Extra action rounds a single-action block may spend before its own action lands; see the loop.
    target_action_reserve: int = 0,
    # Asked before a single-action block completes on its step cap.
    block_completion_judge: GoalJudge | None = None,
    # Appended to the goal, whose Code outline section is last, only as far as the request has room for them.
    code_typed_values: tuple[CodeTypedValue, ...] = (),
    anthropic_cache_markers: bool = False,
    # The submissions a page-level interceptor held for the run's browser context; a local read, never a page call.
    intercepted_submissions: Callable[[], Sequence[InterceptedSubmission]] | None = None,
    # The native dialogs the block's pages opened and how they were answered, each returned once.
    new_dialogs: Callable[[], Sequence[DialogHistoryEntry]] | None = None,
    redact_dialog_text: Redactor | None = None,
) -> LoopOutcome:
    """Run one Task V3 task to completion against `page`, returning the loop outcome.

    `step` is threaded into every LLMCaller.call so the run's cost/tokens/model and LLM
    artifacts attribute to it, except a turn's own model call when `on_turn_start` returns a `step`
    for that turn. `should_cancel` is polled between turns and mid-batch; token
    and wall-clock budgets bound cost beyond the turn/tool-call caps. When a
    `page_fingerprint` sampler is provided, a finish(completed) on an unsettled page IS forced back
    for a bounded re-verification turn; without one, pre-finish re-verification is prompt guidance
    only. `max_settle_deferrals=0` disables that completed-side re-verification while leaving the
    failure-evidence gate, which shares the sampler, intact. `page_probe` is a separate sampler (URL
    plus document nonce) the loop uses to detect whether a failed batched call moved the page.
    `document_identity` also covers the child frames the run acted in; the finish tool uses it to veto a re-ask
    conversion whose document changed. A page-free run has no page to probe."""
    loop_started_at = time.monotonic()
    # Presigned file URLs in the payload carry an HMAC token the model would otherwise have to
    # retype verbatim into a tool call; masking them here and resolving inside the tool handlers
    # (the same boundary credential placeholders already use) avoids that. Page-free runs have no
    # tools to resolve a token with, so the payload stays verbatim for the model to judge directly.
    # Workflow templates render a file parameter straight into the goal, the system guidance and the
    # block URL, so every model-facing text is minted into the same refs as the payload.
    model_starting_url = starting_url
    starting_url_ref: str | None = None
    if page_free:
        refs = OpaqueUrlRefs(masked=parameters, refs={})
        model_goal = goal
        judged_goal = model_goal if checks_goal is None else checks_goal
    else:
        refs = mask_opaque_urls(parameters)
        model_goal = refs.mint_in_text(goal)
        judged_goal = model_goal if checks_goal is None else refs.mint_in_text(checks_goal)
        extra_system_guidance = refs.mint_in_text(extra_system_guidance)
        goal_instructions = refs.mint_in_text(goal_instructions)
        if error_code_mapping:
            error_code_mapping = {code: refs.mint_in_text(str(text)) for code, text in error_code_mapping.items()}
        if skills:
            skills.mint_urls(refs.mint_in_text)
        if unlisted_reask_criteria is not None:
            complete, terminate = unlisted_reask_criteria
            unlisted_reask_criteria = (
                refs.mint_in_text(complete),
                refs.mint_in_text(terminate) if terminate is not None else None,
            )
        # One whole URL, not prose: the text scan would stop at a legal path character such as "'".
        if starting_url and is_signed_url(starting_url):
            model_starting_url = starting_url_ref = refs.derive(starting_url)
    starting_url_withheld = False
    if starting_url_from_page and starting_url and model_starting_url == starting_url:
        # Nothing has seen how that page was reached yet; observe shows its query once it proves an ordinary navigation.
        model_starting_url = hide_url_query(starting_url)
        starting_url_withheld = model_starting_url != starting_url
    # The single model-facing masking boundary reads these off the task context (the chokepoint
    # hide_from_model already runs on every tool result), so a resolved ref echoed by any tool —
    # success or error — is rewritten to its token by membership, without each tool opting in. Set
    # unconditionally (empty when this task minted none): the context is shared across every task block
    # in a workflow run and blocks run sequentially, so this is the boundary's sole writer and a prior
    # block's refs must not linger and mask this block's output to a token only that block's resolver —
    # not this one's — can reverse. A production run always has a context (execute_step establishes it
    # before _execute_task_v3); the None-guard only spares context-free test calls, which carry no real
    # payload to leak. The same dict object, not a copy: a ref derived mid-task (a navigate redirect)
    # must reach the boundary.
    ctx = skyvern_context.current()
    if ctx is not None:
        ctx.opaque_url_refs = refs.refs
    starting_page_fact = (
        starting_page.fact(lambda text: driver_error_detail(text, starting_url_ref))
        if starting_page is not None
        else None
    )
    if starting_page_fact is not None and ctx is not None:
        starting_page_fact = ctx.hide_from_model(starting_page_fact)
    if refs.refs:
        resolve_typed_text = refs.chain(resolve_typed_text)

    # Offer `look` only when this run's model AND this run's screenshot policy will actually deliver
    # the image — `_llm_screenshots_for_call` drops it both for a non-vision model and, for the
    # non-vision-fallback `taskv3-agent-loop` prompt, whenever the run is in the enriched_tree_no_images
    # cohort (an org is pinned there at 100% today). Otherwise `look` would advertise an image the model
    # never sees.
    _ctx = skyvern_context.current()
    vision_enabled = llm_caller.llm_config.supports_vision and (
        _ctx is None
        or _ctx.llm_screenshots_enabled_for_prompt(
            is_vision_fallback_prompt=prompt_name in VISION_FALLBACK_PROMPT_NAMES
        )
    )
    observe_screenshot_width = (
        await app.AGENT_FUNCTION.task_v3_observe_screenshot_width(organization_id=organization_id)
        if vision_enabled and not page_free
        else 0
    )
    # Page-free mode is structural, not advisory: no browser tools exist to call and the system
    # prompt never mentions perception, so a data-only validation cannot read the live DOM.
    # The tier only ever increments under the verify flag, so the kill switch and the omit-vs-zero
    # contract have to agree: with the switch off, a live object would report 0 opportunities for a
    # tier that is turned off rather than saying it was not there.
    semantic_commit_stats = None if page_free or not settings.TASK_V3_SEMANTIC_COMMIT_VERIFY else SemanticCommitStats()

    # Defaulted BEFORE the guard is built: the guard holds this set by reference to exclude files
    # `file_upload` staged, so it has to be the same object the loop writes into.
    if staged_downloads is None:
        staged_downloads = set()

    def _deadline_remaining() -> float | None:
        return None if deadline_seconds is None else (loop_started_at + deadline_seconds) - time.monotonic()

    blank_page_guard = (
        None
        if page_free or restore_page_url is None
        else BlankWorkingPageGuard(
            page_provider,
            restore_page_url,
            downloads_dir=downloads_dir,
            remaining_seconds=_deadline_remaining,
            download_attempts=download_attempts,
            staged_downloads=staged_downloads,
        )
    )

    async def _recover(page: Any) -> bool | None:
        if recover_page is None:
            return None
        async with asyncio.timeout(_deadline_remaining()):
            return await recover_page(page)

    unseen_text = None if page_free else UnseenPageText()
    # The run's URL display: the sampled pre-submit capture's when it has one, else this run's own; closed below.
    display = url_display if url_display is not None else UrlDisplay()
    # A block that only waits on downloads still gets what each frame received, without the failure facts and holds.
    failure_watch = (
        None
        if page_free or (download_settle is None and download_wait is None)
        else DownloadFailureWatch(
            page_provider,
            refs,
            native_download_attempt=native_download_attempt,
            report_failures=download_settle is not None,
            tally_before=download_tally_before,
            # Only a block whose finish selects downloads can hold a provider copy for that selection.
            held_copies=held_download_copies if download_settle is not None else None,
        )
    )
    download_facts = failure_watch.facts if failure_watch is not None and download_settle is not None else None
    file_pickers = FilePickerWatch()
    browser_tools = (
        []
        if page_free
        else build_browser_tools(
            page_provider,
            downloads_dir=downloads_dir,
            organization_id=organization_id,
            resolve_typed_text=resolve_typed_text,
            task_texts=[
                # Not `model_goal`: it can quote an address that an earlier block read on a page.
                judged_goal,
                goal_instructions,
                *([model_starting_url] if model_starting_url and starting_url_given else []),
                *string_leaves([refs.masked, error_code_mapping]),
            ],
            credential_release_guard=credential_release_guard,
            swapped_literal_tokens=swapped_literal_tokens,
            resolve_totp_placeholder=resolve_totp_placeholder,
            opaque_refs=refs,
            vision_enabled=vision_enabled,
            observe_screenshot_width=observe_screenshot_width,
            semantic_commit_stats=semantic_commit_stats,
            unseen_text=unseen_text,
            download_failures=failure_watch,
            download_wait=download_wait,
            download_until=download_until,
            download_baseline=download_baseline,
            uses_cell_downloads=uses_cell_downloads,
            download_tally=download_tally,
            session_downloads=session_downloads,
            recover_page=_recover if recover_page is not None else None,
            url_display=display,
            open_tabs=open_tabs,
            file_pickers=file_pickers,
            asks_person=asks_person,
        )
    )
    last_submission_evidence: str | None = None

    async def _submission_news() -> str:
        nonlocal last_submission_evidence
        if page_free or submission_evidence is None:
            return ""
        try:
            async with asyncio.timeout(_deadline_remaining()):
                evidence = await submission_evidence()
        except TimeoutError:
            return ""
        news = evidence if evidence != last_submission_evidence else ""
        last_submission_evidence = evidence
        return news or ""

    if unseen_text is not None and unseen_text.unreported is not None and submission_evidence is not None:
        page_news = unseen_text.unreported

        async def _unreported() -> str:
            return "\n".join(filter(None, (await page_news(), await _submission_news())))

        unseen_text.unreported = _unreported

    # Withheld whenever offered: code driving the page bypasses the realm ledger the native action tools
    # write, so in-frame fills and submits would be invisible to the data-loss guard and the completion gate.
    code_surface = configured_surface()
    if code_surface.offers_code_tool and not page_free:
        LOG.info("taskv3 code tool withheld", reason="frame_perception", surface=str(code_surface))
    browser_tools = apply_surface(browser_tools, code_surface, None)

    # The fingerprint sampler is caller-built (browser semantics — e.g. peeking without page
    # recovery — live with the dispatcher); the finish gate owns the settle wait, bounded by this
    # run's deadline and cancellation so probing cannot overrun either. Page-free runs never probe.
    activity = ActivityRecency()
    submit_watch = SubmitWatch()
    # A page-free run has no tool that could trigger a download, nor anything to type a verification code into.
    if page_free:
        download_settle = None
        verification_blocker = None
    refuse_input_entry = block_type == BlockType.EXTRACTION
    refuse_navigation = block_type == BlockType.VALIDATION
    deadline_at = time.monotonic() + deadline_seconds if deadline_seconds is not None else None
    block_submissions = (
        submissions_since(intercepted_submissions, time.monotonic())
        if intercepted_submissions is not None and not page_free
        else None
    )
    # A block with its own completion verifier is left to it by every completion judge; the terminate check is not one.
    judge_eligible = goal_check_eligible(
        page_free=page_free,
        download_gated=download_settle is not None,
        extraction_requested=extraction_requested,
    )
    reask_on = unlisted_reask_criteria is not None and bool(unlisted_reask_criteria[0]) and judge_eligible
    premise_on = unlisted_reask_criteria is not None and not page_free
    justify_on = (
        unlisted_reask_criteria is not None
        and not page_free
        and await app.AGENT_FUNCTION.task_v3_justify_hold_enabled(
            task_id=ctx.task_id if ctx is not None else None, organization_id=organization_id
        )
    )
    task_id = ctx.task_id if ctx is not None else None
    file_landed_hold = download_settle is not None and await _hold_enabled(
        FILE_LANDED_HOLD_KILL_SWITCH,
        forced_off=settings.DISABLE_TASK_V3_FILE_LANDED_HOLD,
        disabled_event="taskv3 file landed hold disabled",
        task_id=task_id,
        organization_id=organization_id,
    )
    block_check_on = single_action_block and block_completion_judge is not None and judge_eligible
    tool_trail = ToolTrail() if reask_on or premise_on or block_check_on else None
    reasks: list[UnlistedReask] = []

    def _instructions() -> str:
        return "\n\n".join(text for text in (goal_instructions, *(skills.loaded if skills else ())) if text)

    async def _judge_goal(judge: GoalJudge, *, secret_entered: bool, failure_log: str) -> GoalVerdict:
        assert tool_trail is not None
        timeout = GOAL_CHECK_TIMEOUT_SECONDS
        if deadline_at is not None:
            timeout = min(timeout, deadline_at - time.monotonic() - GOAL_CHECK_DEADLINE_MARGIN_SECONDS)
        redact = goal_check_redactor() if goal_check_redactor is not None else None
        if secret_entered:
            verdict = GoalVerdict("achieved", "", "", "secret_entered", 0.0)
        elif timeout <= 0:
            verdict = GoalVerdict("achieved", "", "", "deadline", 0.0)
        # Measured as the judge would see it: redaction can lengthen the text past the cap.
        elif len(redact(goal_instructions) if redact is not None else goal_instructions) > INSTRUCTIONS_MAX_CHARS:
            # A rule that decides "done" can sit past the cap, and a verdict against a prefix could fail it.
            verdict = GoalVerdict("achieved", "", "", "instructions_too_long", 0.0)
        else:
            verdict = await run_goal_check(
                goal=judged_goal,
                trail=tool_trail,
                judge=judge,
                timeout_seconds=timeout,
                instructions=_instructions(),
                redact=redact,
                failure_log=failure_log,
            )
        return verdict

    async def _block_completion_check() -> GoalVerdict:
        assert block_completion_judge is not None and tool_trail is not None
        # A secret typed before this block does not skip it: every block after a sign-in would then be refused.
        return await _judge_goal(
            block_completion_judge,
            secret_entered=tool_trail.secret_entered_in_loop,
            failure_log="taskv3 block completion judge failed",
        )

    async def _reask_judge(reask_caller: LLMCaller, prompt_name: str, prompt: str) -> dict[str, Any] | None:
        # The run's own model, on its non-flex twin when one exists: flex queueing outlasts the 20s limit.
        # No message history, so the loop's transcript is untouched.
        return await reask_caller.call(
            prompt=prompt,
            prompt_name=prompt_name,
            step=step,
            organization_id=organization_id,
            use_message_history=False,
            force_dict=True,
        )

    def _stop_check_setup() -> tuple[float, Redactor | None, LLMCaller, str | None]:
        """The timeout, redactor and caller a stop check runs with, and why it cannot run, if it cannot."""
        timeout = GOAL_CHECK_TIMEOUT_SECONDS
        if deadline_at is not None:
            timeout = min(timeout, deadline_at - time.monotonic() - GOAL_CHECK_DEADLINE_MARGIN_SECONDS)
        redact = goal_check_redactor() if goal_check_redactor is not None else None
        non_flex_key = app.AGENT_FUNCTION.get_standard_tier_twin_llm_key(llm_caller.llm_key)
        caller = llm_caller
        if non_flex_key and LLMConfigRegistry.is_registered(non_flex_key):
            caller = LLMCaller(non_flex_key)
        skip = None
        if timeout <= 0:
            skip = "deadline"
        # A rule past the cap could be the one that says this stop is right.
        elif len(redact(goal_instructions) if redact is not None else goal_instructions) > INSTRUCTIONS_MAX_CHARS:
            skip = "instructions_too_long"
        return timeout, redact, caller, skip

    async def _unlisted_reask(status: NonCompletedStatus, reason: str) -> UnlistedReask:
        assert unlisted_reask_criteria is not None and tool_trail is not None
        timeout, redact, reask_caller, skip = _stop_check_setup()
        if skip is not None:
            result = UnlistedReask(status, converts=False, skipped_reason=skip, latency_s=0.0)
        else:
            entered = reask_entered_values(
                tool_trail.entered_values,
                is_secret=(lambda value: redact(value) != value) if redact is not None else (lambda value: False),
                excluded={otp.value for otp in iter_totp_from_navigation_inputs(parameters)} if parameters else (),
            )
            result = await run_unlisted_reask(
                # The goal as the loop's model read it, minus earlier blocks and typed rows; the re-ask fences it whole.
                goal=judged_goal,
                complete_criterion=unlisted_reask_criteria[0],
                terminate_criterion=unlisted_reask_criteria[1],
                status=status,
                reason=reason,
                trail=tool_trail,
                judge=functools.partial(_reask_judge, reask_caller, UNLISTED_REASK_PROMPT_NAME),
                timeout_seconds=timeout,
                entered_values=entered,
                instructions=_instructions(),
                redact=redact,
                criteria_untrusted=unlisted_reask_criteria_untrusted,
                instructions_untrusted=unlisted_reask_instructions_untrusted,
            )
        result.llm_key = llm_caller.llm_key
        result.reask_llm_key = reask_caller.llm_key
        reasks.append(result)
        return result

    async def _terminate_premise(reason: str, prior_checks: int) -> None:
        assert unlisted_reask_criteria is not None and tool_trail is not None
        # The run's context object is shared and the next block rewrites its ids; a check that outlives the run must
        # log and attribute under this run's. Set before the first await, inside the check's own context copy.
        if (run_context := skyvern_context.current()) is not None:
            skyvern_context.set(copy.copy(run_context))
        try:
            timeout, redact, caller, skip = _stop_check_setup()
            if not terminate_premise_check:
                result = TerminatePremise(never_overturn="customer_key")
            elif skip is not None and not prior_checks:
                result = TerminatePremise(skipped_reason=skip)
            else:
                result = await run_terminate_premise(
                    goal=judged_goal,
                    complete_criterion=unlisted_reask_criteria[0],
                    terminate_criterion=unlisted_reask_criteria[1],
                    reason=reason,
                    trail=tool_trail,
                    judge=functools.partial(_reask_judge, caller, TERMINATE_PREMISE_PROMPT_NAME),
                    timeout_seconds=timeout,
                    prior_checks=prior_checks,
                    instructions=_instructions(),
                    redact=redact,
                    criteria_untrusted=unlisted_reask_criteria_untrusted,
                    instructions_untrusted=unlisted_reask_instructions_untrusted,
                )
            # Shadow: logged and never acted on. Never the quote or the judge's sentence: both carry page text.
            LOG.info(
                "taskv3 terminate premise",
                **dataclasses.asdict(result),
                why=result.why,
                llm_key=caller.llm_key,
                has_complete_criterion=bool(unlisted_reask_criteria[0]),
            )
        except Exception:
            LOG.warning("taskv3 terminate premise failed", exc_info=True)
        # The run flushes its step archive once, as it ends; a check still running then lands in a fresh one.
        if loop_ended and step is not None:
            try:
                await app.ARTIFACT_MANAGER.flush_step_archive(step.step_id)
            except Exception:
                LOG.warning("taskv3 terminate premise archive flush failed", exc_info=True)

    loop_ended = False
    request_record = (
        None if page_free else RequestRecord(page_provider, refs, new_dialogs, redact_dialog_text, tool_trail)
    )
    answers_hold = request_record is not None and await _hold_enabled(
        UNSEEN_ANSWERS_HOLD_KILL_SWITCH,
        forced_off=settings.DISABLE_TASK_V3_UNSEEN_ANSWERS_HOLD,
        disabled_event="taskv3 unseen answers hold disabled",
        task_id=task_id,
        organization_id=organization_id,
    )
    finish_tool = make_finish_tool(
        unseen_text=unseen_text,
        late_request_lines=request_record.late_lines if request_record is not None and answers_hold else None,
        late_dialogs=request_record.late_dialogs if request_record is not None and answers_hold else None,
        page_fingerprint=None if page_free else (settle_fingerprint or page_fingerprint),
        max_settle_deferrals=max_settle_deferrals,
        pending_marker=None if page_free else pending_marker,
        submit_watch=None if page_free else submit_watch,
        should_cancel=should_cancel,
        deadline_at=deadline_at,
        activity=activity,
        download_settle=download_settle,
        download_wait=download_wait,
        staged_downloads=staged_downloads,
        verification_blocker=verification_blocker,
        unlisted_reask=_unlisted_reask if reask_on else None,
        terminate_premise=_terminate_premise if premise_on else None,
        document_identity=None if page_free else document_identity,
        completion_gate=None if page_free else completion_gate,
        download_facts=download_facts,
        error_code_mapping=error_code_mapping,
        error_code_required=app.AGENT_FUNCTION.task_v3_error_code_required(organization_id=organization_id),
        intercepted_submissions=block_submissions,
        justify_stops=justify_on,
        skills_listed=skills is not None,
        file_landed_hold=file_landed_hold,
        unsaved_downloads=unsaved_downloads,
        untold_downloads=untold_downloads,
        hold_completed_on_landed_file=hold_completed_on_landed_file,
        extraction_requested=extraction_requested,
    )
    # An extraction block cannot enter input, so a yes has nothing to act on there and offering the tool cost a turn.
    context_texts = (
        app.AGENT_FUNCTION.task_v3_application_context_texts(parameters)
        if not page_free
        and run_arm_enabled(APPLICATION_CONTEXT_FLAG, settings.TASK_V3_APPLICATION_CONTEXT)
        and not refuse_input_entry
        else None
    )
    context_task_text, context_age_text, context_defaults_text = context_texts or (None, None, "")
    application_context = (
        ApplicationContext(
            "\n\n".join(text for text in (context_age_text, context_defaults_text) if text),
            payload_qualified=context_task_text is not None,
        )
        if context_texts
        else None
    )
    password_tools: list[ToolSpec] = []
    if (
        on_new_account_password is not None
        and ctx is not None
        and not (page_free or refuse_input_entry or refuse_navigation)
    ):
        hand_over_before_typing(browser_tools, ctx, on_new_account_password)
        # The task's data and the output schema aren't among them, because an earlier block's output can stand there.
        own_texts = {name: refs.mint_in_text(text) for name, text in (customer_texts or {}).items()}
        password_tools = [
            build_new_account_password_tool(ctx, goal_instructions, browser_tools, page_provider, own_texts)
        ]
    tools = (
        browser_tools
        + (extra_tools or [])
        + ([application_context.tool] if application_context else [])
        + password_tools
        + [finish_tool]
    )
    # Inside the guards and the answer audit, so listening starts only once a call runs: the audit's judge can take
    # 20 s, and requests sent meanwhile are not this call's. Answers behind a refusal reach the model at the next turn.
    apply_request_record(tools, request_record, unseen_text)
    # The COMPLETE dispatch list, not just the browser tools: auth / captcha / code tools and finish
    # are appended here and would otherwise be able to inspect and act on a blank page.
    apply_blank_page_guard(tools, blank_page_guard)
    apply_told_session_downloads(tools, session_downloads)
    base_system_prompt = SYSTEM_PROMPT
    if page_free:
        base_system_prompt = PAGE_FREE_SYSTEM_PROMPT
    elif branch_check:
        base_system_prompt = BRANCH_CHECK_SYSTEM_PROMPT
    elif password_tools:
        base_system_prompt = SYSTEM_PROMPT_WITH_PASSWORD_TOOL
    system_prompt = base_system_prompt + extra_system_guidance
    system_prompt += datetime.now(ctx.tz_info if ctx and ctx.tz_info else UTC).strftime(
        "\n\nToday's date is %Y-%m-%d (%A), %Z."
    )
    if refs.refs:
        system_prompt += OPAQUE_URL_GUIDANCE
    age_default_text: str | None = None
    application_defaults_text: str | None = None
    if application_context is None:
        age_default = None if page_free else app.AGENT_FUNCTION.task_v3_age_default(parameters)
        age_default_text, age_default_reason = age_default or (None, None)
        application_defaults = None if page_free else app.AGENT_FUNCTION.task_v3_application_defaults(parameters)
        application_defaults_text, application_defaults_reason = application_defaults or (None, None)
        defaults_text = "\n\n".join(text for text in (age_default_text, application_defaults_text) if text)
        application_payload_qualified = bool(application_defaults_text)
    else:
        application_payload_qualified = application_context.payload_qualified
        age_default_reason, application_defaults_reason = payload_check_reasons(
            application_payload_qualified, age_text_withheld=context_age_text is None
        )
        defaults_text = context_task_text or ""
    declaring = application_context is not None

    def _audit_goal_sources() -> GoalSources | None:
        # Page text a goal field or the workflow system prompt read is not the owner's word: the judge reads it apart
        # from the instructions, where it can state a fact but never direct or allow an answer.
        if goal_sources is None and not (unlisted_reask_instructions_untrusted and goal_instructions):
            return None
        owner = (
            {name: [refs.mint_in_text(part) for part in parts] for name, parts in goal_sources.owner.items()}
            if goal_sources is not None
            else {"goal": [judged_goal]}
        )
        page = (
            {name: [refs.mint_in_text(part) for part in parts] for name, parts in goal_sources.page.items()}
            if goal_sources is not None
            else {}
        )
        if goal_instructions:
            (page if unlisted_reask_instructions_untrusted else owner)["workflow_system_prompt"] = [goal_instructions]
        return GoalSources(owner, page)

    audit_sources = None if page_free else _audit_goal_sources()
    # Only the keywords that are set: an override written against the old signature keeps working on runs that set none.
    audit_options: dict[str, Any] = {}
    if declaring:
        audit_options["declaring"] = True
    if audit_sources is not None:
        audit_options["goal_sources"] = audit_sources
    # Read before each wrapped call: a declaring run's audit stays out of the way until this turns true.
    armed = application_context.audit_armed if application_context else None
    # The judge sees the data and the customer's instructions as the model does.
    answer_audit = (
        None
        if page_free
        else await app.AGENT_FUNCTION.task_v3_answer_basis_audit(
            refs.masked,
            goal="\n\n".join(
                part
                for part in (judged_goal, "" if unlisted_reask_instructions_untrusted else goal_instructions)
                if part
            ),
            organization_id=organization_id,
            step=step,
            **audit_options,
        )
    )
    arm_fields = {"audit_mode_arm": current_run_arm(ANSWER_AUDIT_LOG_ONLY_FLAG)}
    declaration_only_audit = declaring and not application_payload_qualified
    apply_answer_basis_audit(
        tools,
        answer_audit,
        log_only=run_arm_enabled(ANSWER_AUDIT_LOG_ONLY_FLAG, forced=False)
        or (declaration_only_audit and DECLARED_ONLY_AUDIT_LOG_ONLY),
        # These runs can log log_only=true in either arm, so their hold lines carry the trigger.
        log_fields={**arm_fields, "answer_audit_trigger": "declaration"} if declaration_only_audit else arm_fields,
        armed=armed,
    )
    if skills:
        # After the wrappers above: a skill call touches no page, and the request record would stop at it.
        tools += skills.tools
        defaults_text = "\n\n".join(text for text in (defaults_text, skills.list_text) if text)
    # Only the acting model gets typed rows: the judge and re-ask read `judged_goal` on their own model, and an
    # oversized judge prompt fails open. Rows stay unminted because resolve_typed_text was chained to refs above.
    prompt_goal = model_goal
    if code_typed_values:
        # The goal is message 1 of every turn and an over-limit request is refused without retry, so typed rows get
        # what the smallest dispatchable model's input limit leaves after the rest of the request, the tool schemas,
        # and the page-read characters the loop retains (at approx_count_tokens' 4 characters per token).
        rest = (
            build_user_prompt(
                prompt_goal,
                refs.masked,
                model_starting_url,
                starting_url_is_current=starting_url_is_current,
                starting_url_withheld=starting_url_withheld,
                credential_totp_usable=credential_totp_usable,
                secret_placeholders=secret_placeholders,
                starting_page_fact=starting_page_fact,
            )
            + f"\n\n{defaults_text}"
            # The later user messages count too: they join a transcript that already holds the typed rows.
            + (f"\n\n{DECLARE_NOTICE}\n\n{application_context.defaults_text}" if application_context else "")
        )
        budget = (
            (model_input_token_limit(llm_caller.llm_config) or PROMPT_HARD_CEILING_TOKENS)
            - count_tokens(system_prompt)
            - count_tokens(rest)
            - count_tokens(json.dumps([tool.to_openai_tool() for tool in tools]))
            - approx_count_tokens("x" * PERCEPTION_RETAIN_CHARS_HIGH)
        )
        prompt_goal = "\n".join([prompt_goal, *typed_value_rows(code_typed_values, budget)])
    user_prompt = build_user_prompt(
        prompt_goal,
        refs.masked,
        model_starting_url,
        starting_url_is_current=starting_url_is_current,
        starting_url_withheld=starting_url_withheld,
        credential_totp_usable=credential_totp_usable,
        secret_placeholders=secret_placeholders,
        starting_page_fact=starting_page_fact,
    )
    # After the data, never in the system prompt: the data and the task's own instructions outrank the default.
    if defaults_text:
        user_prompt += f"\n\n{defaults_text}"
    opening_read: ToolResult | None = None
    observe_tool = next((tool for tool in tools if tool.name == "observe"), None)
    try:
        if starting_page is not None and starting_page.status is not None and observe_tool is not None:
            # With the status alone the model ends the run on the number or reloads the page, which restarts a check.
            # The model has not decided to touch the page yet, so this read must not change it.
            opening_read = await _passive_page_read(
                observe_tool,
                None if deadline_seconds is None else loop_started_at + deadline_seconds,
                navigation_status=starting_page.status,
            )
        outcome = await run_agent_tool_loop(
            llm_caller=llm_caller,
            same_layer_type_hold=settings.TASK_V3_SAME_LAYER_TYPE_HOLD,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            tools=tools,
            max_turns=max_turns,
            max_tool_calls=max_tool_calls,
            max_action_steps=max_action_steps,
            max_action_steps_ceiling=max_action_steps_ceiling,
            prompt_name=prompt_name,
            organization_id=organization_id,
            call_kwargs=build_call_kwargs(step, llm_caller),
            should_cancel=should_cancel,
            on_action_round=on_action_round,
            on_turn_start=on_turn_start,
            turn_notice=application_context.turn_notice if application_context else None,
            on_turn_end=on_turn_end,
            on_model_returned=turn_dom.wait if turn_dom is not None else None,
            on_pre_action=on_pre_action,
            on_look_screenshots=on_look_screenshots,
            on_page_action=on_page_action,
            max_tokens=max_tokens,
            prefix_ref_tokens=PREFIX_REF_TOKENS,
            max_raw_tokens=MAX_RAW_TOKENS,
            deadline_seconds=deadline_seconds,
            retryable_call_exceptions=(LLMProviderErrorRetryableTask,),
            max_call_retries=DEFAULT_MAX_CALL_RETRIES,
            on_llm_call_exhausted=lambda error: llm_caller.emit_retry_chain_exhausted(error, prompt_name),
            activity=activity,
            submit_watch=None if page_free else submit_watch,
            late_request_lines=None if request_record is None else request_record.late_lines,
            verification_blocker=verification_blocker,
            staged_downloads=staged_downloads,
            opening_read=opening_read,
            passive_reader=functools.partial(_passive_page_read, observe_tool),
            initial_navigation_status=initial_navigation_status,
            initial_target_document_check=initial_target_document_check,
            login_identifier_tokens=login_identifier_tokens,
            swapped_literal_tokens=swapped_literal_tokens,
            login_budget_exempt_tokens=login_budget_exempt_tokens,
            page_probe=None if page_free else page_probe,
            page_fingerprint=None if page_free else page_fingerprint,
            action_effect_fingerprint=None if page_free else action_effect_fingerprint,
            reload_page=None if page_free else reload_page,
            settle_reload_signal=None if page_free else settle_reload_signal,
            submission_evidence=_submission_news,
            final_turn_token_reserve=MAX_TOKENS_PER_ACTION_STEP,
            backstops_for_cap=taskv3_runaway_backstops,
            semantic_commit_stats=semantic_commit_stats,
            refuse_input_entry=refuse_input_entry,
            refuse_navigation=refuse_navigation,
            tool_trail=tool_trail,
            single_action_block=single_action_block,
            target_action_reserve=target_action_reserve,
            completes_on_download=download_settle is not None,
            block_completion_check=_block_completion_check if block_check_on else None,
            unseen_text=unseen_text,
            anthropic_cache_markers=anthropic_cache_markers,
        )
    finally:
        loop_ended = True
        try:
            file_pickers.close()
            if failure_watch is not None:
                failure_watch.close()
            if request_record is not None:
                request_record.close()
            # The context outlives this run; a signal raised as the loop was cancelled must not fire
            # on the next block's first action.
            _exit_ctx = skyvern_context.current()
            if _exit_ctx is not None:
                _exit_ctx.refresh_working_page = False
                _exit_ctx.page_reload_request = None
            # Backstop for the handoff the ticket rides on: the loop can end without a further tool call
            # (budget, cancellation, a raise), leaving the page blank for the next url-less block. In the
            # `finally` because a raising block can still be followed by another one
            # (continue-on-failure); `ensure_live` swallows everything, so it cannot turn a success into
            # a failure or mask the exception on its way out. Bounded by what is left of the run's
            # deadline, and skipped outright once cancelled -- finalization must not outlive either.
            if blank_page_guard is not None:
                _cancelled = False
                if should_cancel is not None:
                    try:
                        _cancelled = await should_cancel()
                    except Exception:
                        _cancelled = False
                if not _cancelled:
                    # The guard bounds itself by `_deadline_remaining`; no second computation here.
                    await blank_page_guard.ensure_live()
        finally:
            # Last and unconditionally, so neither its failure nor an interrupted cleanup above skips the other.
            await display.close()
    if reask_on:
        # Present on every eligible block, so exposure is the share of loops carrying it, asked or not.
        last_reask = reasks[-1] if reasks else None
        outcome.unlisted_reask = {
            "asked": last_reask is not None,
            "original_status": last_reask.original_status if last_reask else None,
            "verdict": last_reask.verdict if last_reask else None,
            "terminate_criterion_holds": last_reask.terminate_criterion_holds if last_reask else None,
            "converts": bool(last_reask and last_reask.converts),
            "converted": bool(last_reask and last_reask.converted),
            "veto": last_reask.veto if last_reask else None,
            "skipped_reason": last_reask.skipped_reason if last_reask else None,
            "latency_s": last_reask.latency_s if last_reask else None,
        }
    if refs.refs:
        outcome.reason = refs.resolve(outcome.reason)
        outcome.converted_from_reason = refs.resolve(outcome.converted_from_reason)
        outcome.extracted_output = refs.resolve_deep(outcome.extracted_output)
    outcome.reason = skyvern_context.redact_new_account_passwords_as_note(outcome.reason)
    outcome.converted_from_reason = skyvern_context.redact_new_account_passwords_as_note(outcome.converted_from_reason)
    outcome.extracted_output = skyvern_context.show_new_account_passwords(outcome.extracted_output)
    LOG.info(
        "taskv3 engine loop finished",
        status=outcome.status,
        extracted_output_type=json_type_name(outcome.extracted_output),
        extracted_list_lengths=_extracted_list_lengths(outcome.extracted_output),
        # The per-run home of the guard class that used to be a prefix on the customer-facing reason:
        # one row per run, so "how often did this policy end a run" is a facet, not a string match.
        guard=outcome.guard,
        turns=outcome.turns,
        tool_calls=outcome.tool_calls,
        tool_seconds=outcome.tool_seconds,
        action_steps=outcome.action_steps,
        no_tool_call_turns=outcome.no_tool_call_turns,
        duration_seconds=time.monotonic() - loop_started_at,
        block_type=block_type,
        dom_arm=turn_dom is not None,
        **(turn_dom.totals() if turn_dom is not None else {}),
        # State at the run's first failed/terminated finish that got past the failure-evidence gate, next to the
        # terminal attempt count; all None when no such finish happened.
        action_attempts=activity.action_attempts,
        attempts_at_hold_gate=activity.attempts_at_hold_gate,
        perceptions_at_hold_gate=activity.perceptions_at_hold_gate,
        status_at_hold_gate=activity.status_at_hold_gate,
        **activity.justify_summary(outcome.status),
        has_navigation_goal=has_navigation_goal,
        # On a declaring run these say what the run received; the two reasons stay the payload check's.
        age_default_rendered=(
            bool(age_default_text)
            if application_context is None
            else application_context.delivered and bool(context_age_text)
        ),
        age_default_reason=age_default_reason,
        application_defaults_rendered=(
            bool(application_defaults_text) if application_context is None else application_context.delivered
        ),
        application_defaults_reason=application_defaults_reason,
        application_payload_qualified=application_payload_qualified,
        application_context_arm=current_run_arm(APPLICATION_CONTEXT_FLAG),
        skills_enabled=ctx.task_v3_skills_enabled[1] if ctx and ctx.task_v3_skills_enabled else None,
        skills_listed=skills is not None,
        gpt6_migration_arm=current_run_arm(GPT6_MIGRATION_FLAG),
        invisible_captcha_absent_arm=current_run_arm(INVISIBLE_CAPTCHA_ABSENT_FLAG),
        captcha_limits_off_arm=current_run_arm(CAPTCHA_LIMITS_OFF_FLAG),
        upload_readback_arm=current_run_arm(UPLOAD_READBACK_FLAG),
        choice_group_readback_arm=current_run_arm(CHOICE_GROUP_READBACK_FLAG),
        application_context=application_context.final_state if application_context else None,
        application_defaults_delivered=application_context.delivered if application_context else None,
        **arm_fields,
        # False on a declaration-only run, whose audit is not the payload check's.
        answer_audit_active=answer_audit is not None and not declaration_only_audit,
        answer_audit_trigger=(
            None
            if answer_audit is None or (armed is not None and not armed())
            else "declaration"
            if declaration_only_audit
            else "payload"
        ),
        # The run's model, so exposure rates on this line split per model like the re-ask line's.
        llm_key=llm_caller.llm_key,
        llm_route_arm=llm_route_arm,
        unlisted_reask=outcome.unlisted_reask,
        # The loop's progress signals ride here rather than on records of their own: this line
        # already fires exactly once per run and already carries block_type, so collapsing removes a
        # per-run indexed event and makes the join to block_type free instead of a second lookup.
        # `status` and `turns` are deliberately not in log_fields() — they are already above.
        **(outcome.telemetry.log_fields() if outcome.telemetry is not None else {}),
    )
    return outcome
