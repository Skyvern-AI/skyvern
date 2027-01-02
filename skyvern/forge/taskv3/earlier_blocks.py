"""What a workflow run has on record from before one of its blocks started: the page actions of each earlier block, how
it ended, and the loop passes. Read from the run's own rows, for that block's prompt."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from itertools import islice
from typing import Any
from urllib.parse import unquote

from playwright.async_api import Page

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.repositories.observer import BlockRow, BlocksStartedBefore
from skyvern.forge.sdk.schemas.tasks import Task, TaskType
from skyvern.forge.sdk.workflow.context_manager import RANDOM_SECRET_ID_PREFIX, TrueCondition, WorkflowRunContext
from skyvern.forge.sdk.workflow.models.block import BaseTaskBlock, CodeBlock, base64_alignments, call_shape
from skyvern.forge.taskv3.goal_composition import (
    DETAILS_WITHHELD,
    REPORT_WITHHELD,
    TYPED_TEXT,
    BlockRecord,
    LoopPass,
    RecordedBlock,
    RecordedError,
    listed_in_prompt,
    quote_page_value,
)
from skyvern.forge.taskv3.handoff_redaction import mask_signed_urls_in_record, sanitize_handoff_url
from skyvern.forge.taskv3.target_label import compose_target_intention, secret_matcher
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER, collect_secret_values_at_any_length
from skyvern.utils.token_counter import count_tokens
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import (
    Action,
    ActionStatus,
    GotoUrlAction,
    KeypressAction,
    reasoning_is_turn_scoped,
)
from skyvern.webeye.actions.key_names import key_writes_character

# More of either never fits the section's token budget.
MAX_EARLIER_BLOCKS = 100
MAX_ACTIONS_PER_TASK = 500
QUOTED_MAX_CHARS = 100
REPORT_MAX_CHARS = 400
# A third of the section's token budget, so that the earlier blocks still fit. A longer condition is left out: cut short
# it is no longer the one that was checked.
CONDITION_MAX_TOKENS = 500

_NO_PAGE_ACTION = frozenset(
    {
        ActionType.COMPLETE,
        ActionType.EXTRACT,
        ActionType.NULL_ACTION,
        ActionType.TERMINATE,
        ActionType.VERIFICATION_CODE,
        ActionType.WAIT,
    }
)
# The tool call that a row of another engine reads as, so that every row gets its words from one place.
_TOOL_BY_ACTION = {
    ActionType.CLICK: "click",
    ActionType.CHECKBOX: "click",
    ActionType.DRAG: "drag",
    ActionType.HOVER: "hover",
    ActionType.INPUT_TEXT: "type",
    ActionType.PASTE_TEXT: "type",
    ActionType.SELECT_OPTION: "select_option",
    ActionType.UPLOAD_FILE: "file_upload",
}
_WORDS_WITHOUT_A_TARGET = {
    ActionType.CLOSE_PAGE: ("Closed a tab", "Tried to close a tab"),
    ActionType.DOWNLOAD_FILE: ("Downloaded a file", "Tried to download a file"),
    ActionType.EXECUTE_JS: ("Ran a script on the page", "Ran a script on the page, which raised an error"),
    ActionType.GO_BACK: ("Went back a page", "Tried to go back a page"),
    ActionType.GO_FORWARD: ("Went forward a page", "Tried to go forward a page"),
    ActionType.LEFT_MOUSE: ("Used the mouse button", "Tried to use the mouse button"),
    ActionType.MOVE: ("Moved the mouse", "Tried to move the mouse"),
    ActionType.NEW_TAB: ("Opened a tab", "Tried to open a tab"),
    ActionType.RELOAD_PAGE: ("Reloaded the page", "Tried to reload the page"),
    ActionType.SCROLL: ("Scrolled", "Tried to scroll"),
    ActionType.SOLVE_CAPTCHA: ("Ran the captcha solver", "Tried to run the captcha solver"),
    ActionType.SWITCH_TAB: ("Switched to another tab", "Tried to switch to another tab"),
}
_KIND_BY_TAG = {"a": "link", "button": "button", "select": "select", "textarea": "textarea"}
# A number as people write one, such as 123-45-6789.
_NUMBER_RE = re.compile(r"[\d ()+./-]+")
# Splits a text at its numbers. The name of a key can hold its digit behind zeros, as in `#key04`.
_NUMBERS_IN_TEXT_RE = re.compile(r"(0+(?=\d)|\d+)")
_LETTERS_AND_DIGITS_RE = re.compile(r"[^\W_]+")
# Fewer letters and digits than this also stand side by side by chance.
_NEVER_BY_CHANCE = 6
# What a stored row shows in place of a secret: Task V3's, for a password that it made, and a stored script's.
_MASKS = (REDACTED_SECRET_PLACEHOLDER, skyvern_context.NEW_ACCOUNT_PASSWORD_NOTE, "••••••••")

# A text as the later block may read it, or None when it touches a secret.
_Cover = Callable[[str | None], str | None]


def true_condition_of(task: Task, task_block: BaseTaskBlock, start_page: Page | None) -> TrueCondition | None:
    """The condition that led to this block, where it is still true to say that it was checked with this page open."""
    condition = task_block.true_condition
    # A retry follows the block's own first try, and an address of its own opens the page anew. A validation judges for
    # itself, so it is not told how another check judged.
    if condition is None or task.retry or task_block.url or task.task_type == TaskType.validation:
        return None
    if start_page is None or start_page is not condition.page or start_page.url != condition.url:
        return None
    return condition if count_tokens(condition.text) <= CONDITION_MAX_TOKENS else None


async def read_block_record(task: Task, condition: TrueCondition | None = None) -> BlockRecord | None:
    """None when the task's block has no row. Raises when the run isn't live here, because then nothing tells what its
    secrets are."""
    run = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(task.workflow_run_id or "")
    organization_id = task.organization_id or ""
    found = await app.DATABASE.observer.get_blocks_started_before_task(
        task.task_id, organization_id=organization_id, limit=MAX_EARLIER_BLOCKS
    )
    if found is None:
        return None
    # Newest first within a task.
    actions = await app.DATABASE.tasks.get_recent_actions_for_tasks(
        [task_id for tries in found.task_ids.values() for task_id in tries],
        organization_id,
        per_task_limit=MAX_ACTIONS_PER_TASK,
    )
    return _record_of(run, found, actions, condition) or _record_of(run, found, actions, condition, with_details=False)


def _record_of(
    run: WorkflowRunContext,
    found: BlocksStartedBefore,
    actions: Sequence[Action],
    condition: TrueCondition | None,
    *,
    with_details: bool = True,
) -> BlockRecord | None:
    """None when the check of the details gives up. Without them, an action is told by its kind and whether it worked."""
    secrets, numbers, codes = _secrets_of(run)
    cover = _cover(secrets, numbers)
    shows_a_secret = CodeBlock.recorded_call_secret_check(run)
    typed: defaultdict[str | None, set[str]] = defaultdict(set)
    used_a_secret: set[str | None] = set()
    for action in actions:
        if action.text and action.status == ActionStatus.completed:
            typed[action.task_id].add(action.text)
        # Engine 1.0 can type a one-time code digit by digit.
        if (
            action.totp_timing_info
            or any(text and cover(text) is None for text in (action.text, _option(action)))
            or (isinstance(action, GotoUrlAction) and _address(action, cover, shows_a_secret) is None)
        ):
            used_a_secret.add(action.task_id)
    by_task: defaultdict[str | None, list[str]] = defaultdict(list)
    for action in actions:
        if words := action_words(
            action,
            cover=cover if with_details and not _may_be_on_a_key(action, secrets, codes) else _leave_out,
            shows_a_secret=shows_a_secret,
            typed=typed[action.task_id],
        ):
            by_task[action.task_id].insert(0, words)

    def actions_of(row: BlockRow) -> tuple[str, ...]:
        tries = found.task_ids.get(row.workflow_run_block_id, [])
        recorded = tuple(words for task_id in tries for words in by_task[task_id])
        return recorded if with_details or not recorded else (*recorded, DETAILS_WITHHELD)

    def report_of(row: BlockRow, said: str | None) -> str | None:
        tries = found.task_ids.get(row.workflow_run_block_id, [])
        said = (said or "").strip()
        # The failure text of any other block was not written for a model: an HTTP request's holds the site's answer.
        if not said or not tries or row.block_type == BlockType.CODE:
            return None
        # A report can tell a secret in words of its own, and an agent step's rows don't name each secret that it used.
        may_tell = bool(secrets) and (row.block_type == BlockType.AGENT_STEP or used_a_secret.intersection(tries))
        if may_tell or not with_details:
            return REPORT_WITHHELD
        own = {text for task_id in tries for text in typed[task_id]}
        return _shown(said, cover, REPORT_MAX_CHARS, typed=own) or REPORT_WITHHELD

    reports = [report_of(row, row.finish_reason or row.failure_reason) for row in found.earlier]
    # A block can fail after its browser part ended well, as when a download can't be sent on.
    failed_with: defaultdict[tuple[str, str], list[BlockRow]] = defaultdict(list)
    untold: set[tuple[str, str]] = set()
    for row, report in zip(reversed(found.earlier), reversed(reports), strict=True):
        if row.status in (BlockStatus.completed, BlockStatus.running):
            continue
        if error := report_of(row, row.failure_reason):
            # A failure can quote a field of the block, so a secret of one or two characters counts here too.
            key = (_label(row, cover), REPORT_WITHHELD if shows_a_secret(error, "") else error)
            failed_with[key].append(row)
            if error not in (report or ""):
                untold.add(key)

    record = BlockRecord(
        label=_label(found.own, cover),
        passes=_loop_passes(found.own, found.containers, cover),
        # A child workflow and a run in a given browser session can start on a page that another run left.
        is_first=not (
            found.containers
            or found.earlier
            or found.older_left_out
            or run.parent_workflow_run_id
            or run.browser_session_id
        ),
        earlier=tuple(
            RecordedBlock(
                label=_label(row, cover),
                passes=_loop_passes(row, found.containers, cover),
                actions=recorded,
                status=row.status,
                report=report,
                ran_a_workflow=row.block_workflow_run_id is not None,
            )
            for row, report in zip(found.earlier, reports, strict=True)
            # The agent step that this block runs in has not ended: it counts only for what it did itself.
            if (recorded := actions_of(row)) or row.status != BlockStatus.running
        ),
        older_left_out=found.older_left_out,
        own_actions=actions_of(found.own),
        true_condition=cover(condition.text) if condition and with_details else None,
        checked_by=(cover(condition.checked_by) if condition else None) or "condition",
        errors=tuple(
            RecordedError(
                label=label,
                passes=_loop_passes(rows[0], found.containers, cover),
                status=rows[0].status,
                text=error,
                times=len(rows),
                at_least=found.older_left_out,
            )
            for (label, error), rows in failed_with.items()
            if (label, error) in untold
        ),
    )
    # A long run has more on record than the check gets through.
    record = listed_in_prompt(record)
    return _without_parts(record, numbers) if with_details else record


def _secrets_of(run: WorkflowRunContext) -> tuple[set[str], set[str], set[str]]:
    """Whatever stands for a secret of the run or of one that it started, also a placeholder, because typing it types
    the secret. Then what of it can show in parts (numbers, as their digits, and one-time codes) and the codes alone."""
    context = skyvern_context.current()
    values = set(context.runtime_secret_values) if context else set()
    codes = app.WORKFLOW_CONTEXT_MANAGER.get_one_time_codes_for_run(run.workflow_run_id)
    for secrets, its_codes in ((run.secrets, run.runtime_otp_values), *run.started_run_secrets):
        codes |= its_codes
        values |= collect_secret_values_at_any_length(secrets)
        values |= {secret_id for secret_id in secrets if secret_id.startswith(RANDOM_SECRET_ID_PREFIX)}
    values |= codes
    numbers = codes | {re.sub(r"\D", "", value) for value in values if _NUMBER_RE.fullmatch(value)}
    return (
        # Two characters stand in nearly every text.
        {value for value in values | numbers if len("".join(value.split())) > 2},
        # The three digits of a CVV also stand in ordinary numbers.
        {number for number in numbers if len(number) > 3},
        codes,
    )


def _may_be_on_a_key(action: Action, secrets: Collection[str], codes: Collection[str]) -> bool:
    """Whether this is a click by an engine that holds secrets itself: a code block all of the run's, engine 1.0 its
    one-time codes. It can enter one on keys that the page shows, and a letter, a word, or a place can name a key."""
    if reasoning_is_turn_scoped(action.description) or not (secrets if action.description else codes):
        return False
    if action.action_type == ActionType.SELECT_OPTION:
        return len((_option(action) or "").strip()) == 1
    return action.action_type in (ActionType.CHECKBOX, ActionType.CLICK, ActionType.HOVER)


def _plain_digits(text: str) -> str:
    """``text`` with its digits as 0 to 9: a page can write them in another script, such as the full-width ４."""
    return re.sub(r"\d", lambda digit: str(int(digit[0])), text)


def _letters_and_digits(text: str) -> list[str]:
    """``text`` without the signs and spaces that a secret can be written with or without."""
    return _LETTERS_AND_DIGITS_RE.findall(_plain_digits(unicodedata.normalize("NFKD", text).casefold()))


def _cover(secrets: Collection[str], numbers: Collection[str]) -> _Cover:
    """This block was not given the ``secrets``, so a text that touches one, also with other signs between its letters
    and digits or inside a longer Base64 text, is left out whole, whatever the run's Mask Secrets setting. In any other
    text, signed addresses and values hidden from the model are masked."""
    context = skyvern_context.current()
    hides_a_secret = secret_matcher((*secrets, *_MASKS))
    in_base64 = {run for secret in secrets for run in base64_alignments(secret)}
    plain = {"".join(_letters_and_digits(secret)) for secret in secrets}
    long = {value for value in plain if len(value) >= _NEVER_BY_CHANCE}
    short = {value for value in plain - long if len(value) > 2}

    def cover(text: str | None) -> str | None:
        if not text or hides_a_secret(text):
            return None
        text_unquoted = unquote(text)
        # A long Base64 text can be wrapped, also within a secret, and whoever decodes it skips the white space.
        unwrapped = "".join(text_unquoted.split())
        if any(run in unwrapped for run in in_base64):
            return None
        groups = _letters_and_digits(text_unquoted)
        joined = "".join(groups)
        digits = re.sub(r"\D", "", joined)
        if any(value in joined for value in long) or any(number in digits for number in numbers):
            return None
        # Only as whole groups, so that a CVV isn't found across the numbers of a date.
        if any(
            "".join(groups[at:end]) in short
            for at in range(len(groups))
            for end in range(at + 1, at + _NEVER_BY_CHANCE)
        ):
            return None
        return mask_signed_urls_in_record(context.hide_from_model(text) if context else text)

    return cover


def _leave_out(_: str | None) -> None:
    return None


def _without_parts(record: BlockRecord, numbers: set[str]) -> BlockRecord | None:
    """A number can stand in the record in parts, such as a birth date that a block picked from three lists. No single
    text shows it then. None when the check for them gives up."""
    context = skyvern_context.SkyvernContext(model_hidden_values=numbers)

    def checked(texts: Sequence[str]) -> list[str]:
        lines = [_NUMBERS_IN_TEXT_RE.split(_plain_digits(text)) for text in texts]
        # Read without the words between them: the check looks only so many words ahead, and a selector can be long.
        numbers_alone = [number for line in lines for number in line[1::2]]
        return context.hide_parts_from_model(lines, numbers_alone)

    texts = [text for block in record.earlier for text in (*block.actions, *filter(None, [block.report]))]
    texts.extend(filter(None, [record.true_condition]))
    texts += record.own_actions
    blocks = checked(texts)
    if skyvern_context.MODEL_HIDDEN_UNCHECKED_PLACEHOLDER in blocks:
        return None
    shown = map(context.hide_from_model, blocks)
    earlier = [
        replace(block, actions=tuple(islice(shown, len(block.actions))), report=next(shown) if block.report else None)
        for block in record.earlier
    ]
    condition = next(shown) if record.true_condition else None
    record = replace(record, earlier=tuple(earlier), true_condition=condition, own_actions=tuple(shown))
    if not record.errors:
        return record
    # A second pass reads the errors together with the blocks, so that an error costs the blocks no detail.
    errors = checked([*texts, *(error.text for error in record.errors)])[len(texts) :]
    shown = map(context.hide_from_model, errors)
    return replace(
        record, errors=tuple(replace(error, text=text) for error, text in zip(record.errors, shown, strict=True))
    )


def _shown(text: str | None, cover: _Cover, limit: int, *, typed: Collection[str] = ()) -> str | None:
    """Covered while it is whole, because a secret that was cut in two no longer matches."""
    covered = cover(" ".join((text or "").split()))
    if not covered:
        return None
    covered = _without(covered, typed)
    return covered if len(covered) <= limit else f"{covered[:limit]}…"


def _without(report: str, typed: Collection[str]) -> str:
    """Typed text is not in the record: a block that knew it filled in and sent a form again that the site had taken and
    emptied."""
    values = sorted({" ".join(text.split()) for text in typed} - {""}, key=len, reverse=True)
    return re.sub(rf"(?<!\w)(?:{'|'.join(map(re.escape, values))})(?!\w)", TYPED_TEXT, report) if values else report


def _label(row: BlockRow, cover: _Cover) -> str:
    return _shown(row.label, cover, QUOTED_MAX_CHARS) or row.block_type


def _loop_passes(row: BlockRow, containers: Mapping[str, BlockRow], cover: _Cover) -> tuple[LoopPass, ...]:
    """The loops around a block, innermost first, each with the pass that the block ran in."""
    passes: list[LoopPass] = []
    while container := containers.get(row.parent_workflow_run_block_id or ""):
        if container.block_type in (BlockType.FOR_LOOP, BlockType.WHILE_LOOP) and row.current_index is not None:
            passes.append(LoopPass(_label(container, cover), row.current_index + 1))
        row = container
    return tuple(passes)


def action_words(
    action: Action, *, cover: _Cover, shows_a_secret: Callable[[str, str], bool], typed: Collection[str]
) -> str | None:
    """One stored page action in words; None for a row that records no action on the page. A name, address, or option
    that touches a secret is left out, and a code block's call that ``shows_a_secret`` is named by its method alone.
    ``typed`` has the texts that were typed in the action's task."""
    if action.status not in (ActionStatus.completed, ActionStatus.failed) or action.action_type in _NO_PAGE_ACTION:
        return None
    succeeded = action.status == ActionStatus.completed
    if fixed := _WORDS_WITHOUT_A_TARGET.get(action.action_type):
        return fixed[0 if succeeded else 1]
    if action.action_type == ActionType.GOTO_URL:
        address = None
        if isinstance(action, GotoUrlAction) and not action.is_magic_link:
            address = sanitize_handoff_url(_address(action, cover, shows_a_secret))
        return (
            f"{'Navigated' if succeeded else 'Tried to navigate'} to "
            f"{quote_page_value(address) if address else 'an address'}"
        )
    if action.action_type == ActionType.KEYPRESS:
        chord = "+".join(action.keys) if isinstance(action, KeypressAction) else ""
        # Codes and passwords are also typed key by key, so only a key that types nothing is named.
        key = None if key_writes_character(chord) else _shown(chord, cover, QUOTED_MAX_CHARS)
        return f"{'Pressed' if succeeded else 'Tried to press'} {key or 'a key'}"
    from_v3 = reasoning_is_turn_scoped(action.description)
    words: str | None
    if action.description and not from_v3:
        call = call_shape(action)
        shown = None if shows_a_secret(call, "") else _shown(call, cover, QUOTED_MAX_CHARS)
        words = f"Called {quote_page_value(shown or call.split(' ', 1)[0])}"
        if not succeeded:
            words = f"{words}, which raised an error"
    else:
        tool = _TOOL_BY_ACTION[action.action_type]
        name, kind = _name_and_kind(action.skyvern_element_data)
        words = action.intention if from_v3 else None
        words = cover(words or compose_target_intention(tool, cover(name), kind, (), succeeded=succeeded))
        words = words or compose_target_intention(tool, None, kind, (), succeeded=succeeded)
        # A page command of an agent step is stored with its prompt, without the element.
        if action.created_by == "script" and (prompt := _shown(action.intention, cover, QUOTED_MAX_CHARS, typed=typed)):
            words = f"{words} ({quote_page_value(prompt)})"
    picked = _picked(action, cover) if succeeded else None
    return f"{words}: {quote_page_value(picked)}" if picked else words


def _name_and_kind(element: Mapping[str, Any] | None) -> tuple[str | None, Any]:
    if not element:
        return None, None
    attributes = element.get("attributes") or {}
    tag = str(element.get("tagName"))
    name = attributes.get("aria-label") or element.get("text") or attributes.get("placeholder")
    kind = attributes.get("role") or (attributes.get("type") if tag == "input" else _KIND_BY_TAG.get(tag))
    return name if isinstance(name, str) else None, kind


def _address(action: GotoUrlAction, cover: _Cover, shows_a_secret: Callable[[str, str], bool]) -> str | None:
    """The address that was opened, or None when it touches a secret."""
    return None if shows_a_secret(call_shape(action), action.url) else cover(action.url)


def _picked(action: Action, cover: _Cover) -> str | None:
    """The option that was picked; for a typed text see ``_without``."""
    return _shown(_option(action), cover, QUOTED_MAX_CHARS)


def _option(action: Action) -> str | None:
    return action.option.label or action.option.value if action.option else None
