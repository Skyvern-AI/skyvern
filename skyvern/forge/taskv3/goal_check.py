"""The goal check asks whether the evidence contradicts a single-action block's step-cap completion.
The goal-check judge never sees the agent's reason or reported output."""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

import structlog

from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.exceptions import BaseLLMError
from skyvern.utils.strings import escape_code_fences, neutralize_untrusted_web_page_data_sentinels

LOG = structlog.get_logger()

GOAL_CHECK_PROMPT_NAME = "taskv3-goal-check"
# The goal-check prompt as asked on a step-cap block completion.
BLOCK_COMPLETION_CHECK_PROMPT_NAME = "taskv3-block-completion-check"
GOAL_CHECK_TIMEOUT_SECONDS = 20.0
TRAIL_SIZE = 8
RESULT_MAX_CHARS = 2000
RESULT_HEAD_CHARS = 1400
RESULT_TAIL_CHARS = 600
PAGE_READ_MAX_CHARS = 16000
INSTRUCTIONS_MAX_CHARS = 4000
TRUNCATION_MARKER = "…[truncated]…"
SCREENSHOT_QUOTE_PREFIX = "SCREENSHOT:"
TERMINATE_PREMISE_PROMPT_NAME = "taskv3-terminate-premise-check"
REASON_MAX_CHARS = 2000
# Minimum length of the premise judge's quote after whitespace is collapsed.
PREMISE_QUOTE_MIN_CHARS = 4
# A line of `observe` that says where its text lies, as `loop.PAGE_TEXT_LINES` spells it.
_PLACED_TEXT_RE = re.compile(r"text [a-z ]+: ")

GoalJudge = Callable[[str], Awaitable[dict[str, Any] | None]]
Redactor = Callable[[str], str]
Verdict = Literal["achieved", "not_achieved", "impossible"]
NonCompletedStatus = Literal["failed", "terminated"]


@dataclass(frozen=True)
class TrailEntry:
    tool: str
    status: Literal["ok", "error"]
    content: str
    perception: bool
    page_changing: bool
    # A file's text shows nothing about the page, so a quote that must come from the page can't come from it.
    reads_file: bool = False
    secret_entered: bool = False
    # Browser-dialog lines this call reported, apart from `content` so no cut of a long result drops them.
    dialogs: list[str] = field(default_factory=list)


class ToolTrail:
    def __init__(self, size: int = TRAIL_SIZE) -> None:
        self.entries: deque[TrailEntry] = deque(maxlen=size)
        # Dialogs reported before any call is on the trail. The first entry takes them.
        self.early_dialogs: list[str] = []
        self.page_read: TrailEntry | None = None
        self.calls_since_page_read = 0
        self.page_changes_since_page_read = 0
        # Only this loop's own calls: the typed secret can still be on screen, possibly in the run's first screenshot.
        self.secret_entered_in_loop = False
        self.last_page_change: TrailEntry | None = None

    def record(self, entry: TrailEntry) -> None:
        self.entries.append(entry)
        entry.dialogs.extend(self.early_dialogs)
        self.early_dialogs.clear()
        if entry.page_changing:
            self.last_page_change = entry
        self.secret_entered_in_loop = self.secret_entered_in_loop or entry.secret_entered
        if entry.perception and entry.status == "ok":
            self.page_read = entry
            self.calls_since_page_read = 0
            self.page_changes_since_page_read = 0
            return
        self.calls_since_page_read += 1
        if entry.page_changing:
            self.page_changes_since_page_read += 1

    def record_dialogs(self, lines: str | None) -> None:
        """Adds them to the latest call: an entry of their own would count as a tool call and push one off the trail."""
        if lines:
            (self.entries[-1].dialogs if self.entries else self.early_dialogs).append(lines)


@dataclass
class GoalVerdict:
    verdict: Verdict
    quote: str
    missing: str
    skipped_reason: str | None
    latency_s: float


def goal_check_eligible(*, page_free: bool, download_gated: bool, extraction_requested: bool) -> bool:
    """Blocks with their own completion check (page-free validation, the missing-extraction veto) and download
    blocks, whose outcome is a file the page-reading judges cannot see, get no goal judge."""
    return not page_free and not download_gated and not extraction_requested


def _truncate_result(text: str) -> str:
    if len(text) <= RESULT_MAX_CHARS:
        return text
    return text[:RESULT_HEAD_CHARS] + TRUNCATION_MARKER + text[-RESULT_TAIL_CHARS:]


def _head(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + TRUNCATION_MARKER


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _untrusted(text: str) -> str:
    """Page-derived text as fenced prompt data: it cannot open a code fence or close its own data block."""
    return neutralize_untrusted_web_page_data_sentinels(escape_code_fences(text))


def _render_evidence(trail: ToolTrail, redact: Redactor) -> tuple[str, str, str, str, tuple[str, ...]]:
    """The trail block, the page-read age, the page read, the evidence text a quote must come from, and each
    rendered result, without its dialogs, recorded after the last page-changing call. Every input is redacted before
    it is truncated, so a cut cannot split a secret past the redactor."""

    def _dialogs(lines: list[str]) -> str:
        return _untrusted(_truncate_result(redact("\n".join(lines))))

    blocks: list[str] = []
    evidence: list[str] = []
    if trail.early_dialogs:
        blocks.append(_dialogs(trail.early_dialogs))
        evidence.append(blocks[0])
    post_action: list[str] = []
    # A change that rolled off the bounded trail precedes every entry still on it.
    after_change = trail.last_page_change is not None and not any(
        entry is trail.last_page_change for entry in trail.entries
    )
    for i, entry in enumerate(trail.entries, start=1):
        if entry is trail.page_read:
            body = "(see MOST RECENT PAGE READ)"
        else:
            body = _untrusted(_truncate_result(redact(entry.content)))
            evidence.append(body)
            if after_change and not entry.reads_file:
                post_action.append(body)
        if entry.dialogs:
            dialogs = _dialogs(entry.dialogs)
            # Not `post_action`: a dialog's words are not text of the page the agent stopped on.
            evidence.append(dialogs)
            body += f"\n{dialogs}"
        if entry is trail.last_page_change:
            after_change = True
        blocks.append(f"[{i}] {entry.tool}\n-> status: {entry.status}\n{body}")
    if trail.page_read is None:
        page_read = "(no page read available)"
        page_read_age = "no page read available"
    else:
        content = redact(trail.page_read.content)
        if trail.page_read.tool == "observe":
            # The fields and controls come after the page's texts, which alone can take all the room.
            content = "\n".join(sorted(content.split("\n"), key=lambda line: bool(_PLACED_TEXT_RE.match(line))))
        page_read = _untrusted(_head(content, PAGE_READ_MAX_CHARS))
        evidence.append(page_read)
        if trail.last_page_change is not None and trail.page_changes_since_page_read == 0:
            post_action.append(page_read)
        page_read_age = (
            f"taken {_plural(trail.calls_since_page_read + 1, 'tool call')} before finish; "
            f"{_plural(trail.page_changes_since_page_read, 'page-changing action')} happened after it"
        )
    return "\n\n".join(blocks), page_read_age, page_read, "\n".join(evidence), tuple(post_action)


def render_goal_check_prompt(
    goal: str, trail: ToolTrail, instructions: str = "", redact: Redactor | None = None
) -> tuple[str, str]:
    """The judge prompt, and the evidence text a contradicting quote must come from."""
    if redact is None:
        redact = str
    tool_trail, page_read_age, page_read, evidence, _ = _render_evidence(trail, redact)
    prompt = prompt_engine.load_prompt(
        GOAL_CHECK_PROMPT_NAME,
        goal=redact(goal),
        instructions=redact(instructions),
        n_calls=len(trail.entries),
        tool_trail=tool_trail,
        page_read_age=page_read_age,
        page_read=page_read,
    )
    return prompt, evidence


def render_terminate_premise_prompt(
    *,
    goal: str,
    complete_criterion: str,
    terminate_criterion: str | None,
    reason: str,
    trail: ToolTrail,
    instructions: str = "",
    redact: Redactor | None = None,
    criteria_untrusted: bool = False,
    instructions_untrusted: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """The terminate-premise prompt and the post-action evidence its quote must come from."""
    if redact is None:
        redact = str
    tool_trail, page_read_age, page_read, _, post_action = _render_evidence(trail, redact)
    criterion = _untrusted if criteria_untrusted else str
    instruction = _untrusted if instructions_untrusted else str
    prompt = prompt_engine.load_prompt(
        TERMINATE_PREMISE_PROMPT_NAME,
        # Always fenced: the goal carries no provenance here, so a page value rendered into it reads as data.
        goal=_untrusted(redact(goal)),
        complete_criterion=criterion(redact(complete_criterion)),
        terminate_criterion=criterion(redact(terminate_criterion or "")),
        criteria_untrusted=criteria_untrusted,
        instructions=instruction(redact(instructions)),
        instructions_untrusted=instructions_untrusted,
        reason=_untrusted(_head(redact(reason), REASON_MAX_CHARS)),
        n_calls=len(trail.entries),
        tool_trail=tool_trail,
        page_read_age=page_read_age,
        page_read=page_read,
    )
    return prompt, post_action


def _grounded(quote: str, evidence: str) -> bool:
    if quote.startswith(SCREENSHOT_QUOTE_PREFIX):
        return True
    collapsed = _collapse(quote)
    return bool(collapsed) and collapsed in _collapse(evidence)


async def _ask(
    prompt: str, judge: GoalJudge, timeout_seconds: float, failure_log: str
) -> tuple[dict[str, Any] | None, str | None]:
    """The judge's response, or None and why there is none. The caller decides what a non-answer means."""
    try:
        async with asyncio.timeout(timeout_seconds):
            response = await judge(prompt)
    except TimeoutError:
        return None, "timeout"
    except BaseLLMError as exc:
        # The class only: a malformed-response error carries the judge's raw output, quote included.
        LOG.warning(failure_log, error_type=type(exc).__name__)
        return None, "judge_error"
    except Exception:
        LOG.warning(failure_log, exc_info=True)
        return None, "judge_error"
    if response is None:
        return None, "judge_declined"
    if not isinstance(response, dict):
        return None, "unparseable"
    return response, None


async def run_goal_check(
    *,
    goal: str,
    trail: ToolTrail,
    judge: GoalJudge,
    timeout_seconds: float,
    instructions: str = "",
    redact: Redactor | None = None,
    failure_log: str = "taskv3 goal check judge failed",
) -> GoalVerdict:
    """Every failure to reach a grounded verdict accepts the completion (verdict "achieved") and says why."""
    started = time.monotonic()

    def _fail_open(reason: str, quote: str = "", missing: str = "") -> GoalVerdict:
        return GoalVerdict("achieved", quote, missing, reason, time.monotonic() - started)

    try:
        prompt, evidence = render_goal_check_prompt(goal, trail, instructions, redact)
    except Exception:
        LOG.warning(failure_log, exc_info=True)
        return _fail_open("judge_error")
    response, skipped_reason = await _ask(prompt, judge, timeout_seconds, failure_log)
    if response is None:
        return _fail_open(skipped_reason or "judge_declined")
    verdict = response.get("verdict")
    if verdict not in ("achieved", "not_achieved", "impossible"):
        return _fail_open("unparseable")
    quote = str(response.get("quote") or "")
    missing = str(response.get("missing") or "")
    if verdict != "achieved" and not _grounded(quote, evidence):
        return _fail_open("ungrounded_quote", quote, missing)
    return GoalVerdict(verdict, quote, missing, None, time.monotonic() - started)


# Stops a handed-back turn could make worse: continuing past them pays, deletes, submits or attests.
NEVER_OVERTURN_KINDS = frozenset({"designed", "consent", "legal", "credential", "payment", "deletion", "irreversible"})


@dataclass
class TerminatePremise:
    """Whether a terminated finish rests on a condition the page does not meet, so that one turn would be handed
    back. Shadow only: nothing reads `would_overturn` but the log. Holds only validated values, never page text."""

    would_overturn: bool = False
    never_overturn: str | None = None
    skipped_reason: str | None = None
    latency_s: float = 0.0
    condition: str | None = None
    stop_kind: str | None = None
    cited: str | None = None
    unmet_kind: str | None = None
    quote_chars: int = 0

    @property
    def why(self) -> str:
        if self.never_overturn is not None:
            return f"never_overturn:{self.never_overturn}"
        if self.skipped_reason is not None:
            return f"skipped:{self.skipped_reason}"
        return "unmet_on_page" if self.would_overturn else f"condition_{self.condition}"


async def run_terminate_premise(
    *,
    goal: str,
    complete_criterion: str,
    terminate_criterion: str | None,
    reason: str,
    trail: ToolTrail,
    judge: GoalJudge,
    timeout_seconds: float,
    prior_checks: int,
    instructions: str = "",
    redact: Redactor | None = None,
    criteria_untrusted: bool = False,
    instructions_untrusted: bool = False,
) -> TerminatePremise:
    """Fails closed: anything short of a grounded "unmet" on a stop off the never-overturn list keeps the stop."""
    started = time.monotonic()
    result = TerminatePremise()
    if prior_checks:
        result.never_overturn = "second_terminate"
        return result
    try:
        prompt, current = render_terminate_premise_prompt(
            goal=goal,
            complete_criterion=complete_criterion,
            terminate_criterion=terminate_criterion,
            reason=reason,
            trail=trail,
            instructions=instructions,
            redact=redact,
            criteria_untrusted=criteria_untrusted,
            instructions_untrusted=instructions_untrusted,
        )
        # A quote must come from the page the agent stopped on; with no page change on the trail, all of it is.
        if trail.last_page_change is None:
            current = (_render_evidence(trail, redact or str)[3],)
    except Exception:
        LOG.warning("taskv3 terminate premise render failed", exc_info=True)
        result.skipped_reason = "judge_error"
        return result
    response, result.skipped_reason = await _ask(
        prompt, judge, timeout_seconds, "taskv3 terminate premise judge failed"
    )
    result.latency_s = time.monotonic() - started
    if response is None:
        return result
    condition, kind, cited, quote = (response.get(key) for key in ("condition", "stop_kind", "cited", "quote"))
    if (
        condition not in ("met", "unmet", "unclear")
        or not isinstance(kind, str)
        or kind not in NEVER_OVERTURN_KINDS | {"none"}
        or cited not in ("termination_criterion", "instruction", "goal", "none")
    ):
        result.skipped_reason = "unparseable"
        return result
    result.condition, result.stop_kind, result.cited = condition, kind, cited
    if response.get("unmet_kind") in ("equivalent", "premise_absent"):
        result.unmet_kind = response["unmet_kind"]
    result.quote_chars = len(quote) if isinstance(quote, str) else 0
    if kind != "none":
        result.never_overturn = kind
    elif condition == "unmet":
        if cited == "none":
            result.skipped_reason = "no_cited_condition"
        elif not isinstance(quote, str) or not quote.strip() or quote.startswith(SCREENSHOT_QUOTE_PREFIX):
            result.skipped_reason = "no_text_quote"
        # Short text such as "Pay" is on any page, so it cannot show the condition is unmet.
        elif len(_collapse(quote)) < PREMISE_QUOTE_MIN_CHARS or not any(_grounded(quote, text) for text in current):
            result.skipped_reason = "quote_not_in_evidence"
        else:
            result.would_overturn = True
    return result
