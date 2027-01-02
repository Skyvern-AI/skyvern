from __future__ import annotations

import asyncio
import builtins
import datetime
import hashlib
import html
import os
import re
import secrets
import threading
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache, lru_cache, partial
from itertools import accumulate, groupby, islice, product, zip_longest
from operator import itemgetter
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Container,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Protocol,
    Sequence,
    TypedDict,
)
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import structlog
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from skyvern.config import settings
from skyvern.forge.sdk.core.escaped_secrets import (
    BEGINNING_LENGTH,
    ESCAPE_MARKERS,
    EscapedSecret,
    decoding_stages,
    escaped_secret,
    shows_escaped_secret,
)
from skyvern.forge.sdk.core.signing_secrets import SigningScope, keyed_digest, stored_digests
from skyvern.schemas.run_enums import RunEngine
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.browser_health import BrowserHealth, BrowserOperation, FrameKind

if TYPE_CHECKING:
    from playwright.async_api import FileChooser, Frame, Page

    from skyvern.forge.sdk.browser_action_policy import BrowserActionPolicy, RuntimeOriginAuthority
    from skyvern.forge.sdk.browser_action_preflight import ObservationEpoch, ObservedTabs
    from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType

    # Deferred for the same reason: the experimentation module reads this context, so importing it
    # here at runtime would cycle. String annotation below.
    from skyvern.forge.sdk.experimentation.workflow_block_engine import WorkflowBlockEngineArmDecision
    from skyvern.forge.sdk.workflow.models.run_limits import LimitReached

    # Deferred import: skyvern_context.py sits below the service layer and
    # must not pull a service module at import time. String annotation below.
    from skyvern.services.script_reviewer_v3.budget import RunBudget
    from skyvern.webeye.actions.actions import Action
    from skyvern.webeye.browser_state import BrowserState
    from skyvern.webeye.typed_logins import TypingBlock
    from skyvern.webeye.utils.challenge_solve_record import ChallengeSolveReceipt


@dataclass
class ExternalOTPUse:
    """Externally delivered one-time codes already entered in this task, kept apart from ``multi_field_totp``.

    Clearing, remounts, replans, URL changes, ``reset_attempt`` and cache restores rebuild that binding; none
    of them makes an entered code enterable again. Entering, and pressing the group's submit control, are
    recorded separately; whether the site accepted a code is never inferred.
    """

    expected_digits: int
    # Fingerprints of codes whose whole value reached the group, or was sent without a confirmed read-back.
    used_code_hashes: frozenset[str] = field(default_factory=frozenset, repr=False)
    current_code_hash: str | None = field(default=None, repr=False)
    # Codes whose bound submit control or Enter was pressed (or may have been, if the press failed late).
    submitted_code_hashes: frozenset[str] = field(default_factory=frozenset, repr=False)
    # time.monotonic() limit, fixed when the current code was entered, for a step that can only repeat it.
    deadline: float | None = None
    # Start of a dispatched press on the group's resend control; authorizes one fetch.
    resend_requested_at: datetime.datetime | None = None
    resend_attempted: bool = False
    # Latched once the task is to end here, so a failed terminate action cannot reopen code entry.
    terminal_reasoning: str | None = None
    terminal_error_code: str | None = None


@dataclass
class MultiFieldTotpAttempt:
    box_element_ids: list[str]
    expected_digits: int
    code_source: str
    valid_from: float | None = None
    valid_until: float | None = None
    filled_code_hash: str | None = field(default=None, repr=False)
    filled_at: float | None = None
    filled_url: str | None = None
    filled_loader_id: str | None = None
    fill_verified: bool = False
    hint_code: str | None = field(default=None, repr=False)
    credential_placeholders: frozenset[str] = field(default_factory=frozenset, repr=False)
    external_code_obtained_at: float | None = None
    filled_group_identity: str | None = field(default=None, repr=False)
    observed_max_filled: int = 0


@dataclass(frozen=True)
class UnconsumedOTPCode:
    """A polled verification code handed to a plan that did not type it.

    ``obtained_at`` is the wall-clock time the code was fetched, not the time it was handed over, so
    carrying it to a later plan cannot extend how long it is considered worth submitting.
    """

    value: str = field(repr=False)
    obtained_at: float


@dataclass(frozen=True)
class TypedCodeInParts:
    """A code that a person typed in the app, on a page that takes it in parts, such as a box for each digit.

    The model gets ``stand_in``, invented characters that all differ. So each part of it that the model types names one
    part of ``code``, and the run types that. ``part_sizes`` says how many characters each of the page's inputs takes.
    """

    code: str = field(repr=False)
    stand_in: str
    part_sizes: dict[str, int]

    def real_part(self, text: str | None, element_id: str | None) -> str | None:
        part = strip_multi_field_totp_code_separators(text or "")
        start = self.stand_in.find(part) if part else -1
        if start < 0:
            return None
        end = start + len(part)
        if part != self.stand_in:
            # Only whole parts count: "1" in an input for three characters is a country code, not a piece of the code.
            size = self.part_sizes.get(element_id or "")
            if size is None or start % size or end % size:
                return None
        return self.code[start:end]


@dataclass
class MultiFieldTotpRejection:
    rejected_code_hash: str = field(repr=False)
    rejected_at: datetime.datetime
    rejected_valid_from: float | None
    original_reason: str
    retry_used: bool = False
    submitted_at: datetime.datetime | None = None
    expected_digits: int = 6
    hint_code: str | None = field(default=None, repr=False)
    rejected_code_obtained_at: datetime.datetime | None = None
    delivered_code_hashes: set[str] = field(default_factory=builtins.set, repr=False)

    def __post_init__(self) -> None:
        self.delivered_code_hashes.add(self.rejected_code_hash)


def multi_field_totp_retry_budget_exhausted(
    task_id: str | None = None,
    *,
    log_refusal: bool = False,
    workflow_run_id: str | None = None,
    step_id: str | None = None,
) -> bool:
    context = current()
    task_id = task_id or (context.task_id if context else None)
    rejection = context.multi_field_totp_rejections.get(task_id) if context and task_id else None
    if rejection is None or not rejection.retry_used:
        return False
    if log_refusal:
        LOG.info(
            "Multi-field TOTP retry skipped",
            reason="retry_budget_exhausted",
            task_id=task_id,
            workflow_run_id=workflow_run_id or (context.workflow_run_id if context else None),
            step_id=step_id or (context.step_id if context else None),
        )
    return True


_MULTI_FIELD_TOTP_SEPARATORS = frozenset("-–—.·:/")


def strip_multi_field_totp_code_separators(value: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", value)
        if not char.isspace() and char not in _MULTI_FIELD_TOTP_SEPARATORS
    )


def find_multi_field_totp_code_spans(
    text: str, *, hashes: Iterable[str], expected_digits: int | Iterable[int], raw_forms: Iterable[str]
) -> list[tuple[int, int]]:
    """Find original-text spans using bounded gapped scans and a trie of known literal forms."""
    lengths = (expected_digits,) if isinstance(expected_digits, int) else expected_digits
    known_hashes = builtins.set(hashes)
    hashes_by_length = {length: known_hashes.copy() for length in lengths}
    literals: dict[str, Any] = {}
    max_literal_length = 0
    for form in raw_forms:
        if not form:
            continue
        canonical = strip_multi_field_totp_code_separators(form)
        if canonical:
            hashes_by_length.setdefault(len(canonical), builtins.set()).add(
                hashlib.sha256(canonical.encode()).hexdigest()
            )
        for spelling in (form, unicodedata.normalize("NFKC", form), canonical):
            if not spelling:
                continue
            spelling = "".join(unicodedata.normalize("NFKC", char) for char in spelling)
            branch = literals
            for char in spelling:
                branch = branch.setdefault(char, {})
            branch[""] = True
            max_literal_length = max(max_literal_length, len(spelling))
    normalized = [unicodedata.normalize("NFKC", char) for char in text]
    alphanumeric = [char.isalnum() or normalized[index].isalnum() for index, char in enumerate(text)]
    max_digits = max(hashes_by_length, default=0)
    spans: list[tuple[int, int]] = []
    covered_until = 0
    for start in range(len(text)):
        if start < covered_until or (start and alphanumeric[start - 1]):
            continue
        best_end = start
        branch = literals
        for index in range(start, min(len(text), start + max_literal_length)):
            for char in normalized[index]:
                branch = branch.get(char, {})
            if not branch:
                break
            if "" in branch and (index + 1 == len(text) or not alphanumeric[index + 1]):
                best_end = index + 1
        if alphanumeric[start]:
            digest = hashlib.sha256()
            digits = 0
            for index in range(start, min(len(text), start + 8 * max_digits)):
                char = normalized[index]
                if char.isalnum():
                    digits += len(char)
                    if digits > max_digits:
                        break
                    digest.update(char.encode())
                    if (
                        digits in hashes_by_length
                        and (index + 1 == len(text) or not alphanumeric[index + 1])
                        and digest.hexdigest() in hashes_by_length[digits]
                    ):
                        best_end = max(best_end, index + 1)
                    if digits == max_digits:
                        break
                elif char and all(c.isspace() or c in _MULTI_FIELD_TOTP_SEPARATORS for c in char):
                    continue
                else:
                    break
        if best_end > start:
            spans.append((start, best_end))
            covered_until = best_end
    return spans


def mask_multi_field_totp_text(
    text: str,
    *,
    hashes: Iterable[str],
    expected_digits: int | Iterable[int],
    raw_forms: Iterable[str],
    replacement: str = "*",
) -> str:
    pieces: list[str] = []
    cursor = 0
    for start, end in find_multi_field_totp_code_spans(
        text, hashes=hashes, expected_digits=expected_digits, raw_forms=raw_forms
    ):
        pieces.extend((text[cursor:start], replacement))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _multi_field_totp_mask_context(task_id: str | None) -> tuple[builtins.set[str], int, builtins.set[str]]:
    context = current()
    if context is None:
        return builtins.set(), 0, builtins.set()
    task_id = task_id or context.task_id or ""
    attempt = context.multi_field_totp.get(task_id)
    rejection = context.multi_field_totp_rejections.get(task_id)
    forms = builtins.set(context.multi_field_totp_mask_values.get(task_id, ()))
    forms.update(context.multi_field_totp_rejected_candidates.get(task_id, ()))
    if code := context.totp_codes.get(f"{task_id}_totp_cache"):
        forms.add(code)
    return (
        rejection.delivered_code_hashes if rejection else builtins.set(),
        rejection.expected_digits if rejection else attempt.expected_digits if attempt else 0,
        forms,
    )


def is_multi_field_totp_candidate(value: str | None, task_id: str | None = None) -> bool:
    if not value:
        return False
    hashes, digits, forms = _multi_field_totp_mask_context(task_id)
    return bool(find_multi_field_totp_code_spans(value, hashes=hashes, expected_digits=digits, raw_forms=forms))


def multi_field_totp_masking_task_ids() -> builtins.set[str]:
    context = current()
    if context is None:
        return builtins.set()
    return (
        context.multi_field_totp.keys()
        | context.multi_field_totp_rejections.keys()
        | context.multi_field_totp_mask_values.keys()
        | context.multi_field_totp_rejected_candidates.keys()
    )


MULTI_FIELD_TOTP_ARTIFACT_SCAN_LIMIT = 2 * 1024 * 1024


def multi_field_totp_artifact_scan_allowed(size: int) -> bool:
    if size <= MULTI_FIELD_TOTP_ARTIFACT_SCAN_LIMIT:
        return True
    LOG.info("Multi-field OTP artifact masking skipped", reason="size")
    return False


def mask_multi_field_totp_artifact_text(text: str, *, replacement: str) -> str:
    context = current()
    task_ids = multi_field_totp_masking_task_ids()
    if context is None or not task_ids:
        return text
    if not multi_field_totp_artifact_scan_allowed(len(text)):
        return text
    if not text.isascii() and not multi_field_totp_artifact_scan_allowed(len(text.encode())):
        return text
    hashes: builtins.set[str] = builtins.set()
    lengths: builtins.set[int] = builtins.set()
    forms: builtins.set[str] = builtins.set()
    fingerprints: list[tuple[frozenset[str], int]] = []
    for task_id in task_ids:
        task_hashes, digits, task_forms = _multi_field_totp_mask_context(task_id)
        hashes.update(task_hashes)
        if digits:
            lengths.add(digits)
        forms.update(task_forms)
        cached = context.multi_field_totp_artifact_fingerprints.get(task_id)
        if cached is None or cached[0] != task_forms:
            required = []
            for form in task_forms:
                canonical = strip_multi_field_totp_code_separators(form)
                characters = frozenset(char for char in canonical if char.isalnum())
                if characters:
                    required.append((characters, sum(char.isalnum() for char in canonical)))
            cached = (frozenset(task_forms), tuple(required))
            context.multi_field_totp_artifact_fingerprints[task_id] = cached
        fingerprints.extend(cached[1])
    known_form_hashes = {
        hashlib.sha256(strip_multi_field_totp_code_separators(form).encode()).hexdigest() for form in forms
    }
    normalized = text if text.isascii() else unicodedata.normalize("NFKC", text)
    possible_lengths = [length for chars, length in fingerprints if all(char in normalized for char in chars)]
    if hashes - known_form_hashes:
        possible_lengths.extend(lengths)
    if not possible_lengths:
        return text
    minimum = min(possible_lengths)
    if minimum and sum(1 for _ in islice(re.finditer(r"[^\W_]", normalized), minimum)) < minimum:
        return text
    return mask_multi_field_totp_text(
        text, hashes=hashes, expected_digits=lengths, raw_forms=forms, replacement=replacement
    )


def register_multi_field_totp_candidate(
    value: str | None, *, task_id: str | None = None, for_multi_field: bool = False
) -> builtins.set[str]:
    if not value:
        return builtins.set()
    normalized = unicodedata.normalize("NFKC", value)
    forms = {value, normalized, strip_multi_field_totp_code_separators(value)} - {""}
    context = current()
    if context is not None:
        for form in forms:
            context.register_secret_value(form)
        task_id = task_id or context.task_id
        if for_multi_field and task_id:
            context.multi_field_totp_mask_values.setdefault(task_id, builtins.set()).update(forms)
    return forms


def is_rejected_multi_field_totp_candidate(value: str | None, task_id: str | None = None) -> bool:
    context = current()
    if context is None or not value:
        return False
    task_id = task_id or context.task_id
    forms = context.multi_field_totp_rejected_candidates.get(task_id or "", ())
    return (0, len(value)) in find_multi_field_totp_code_spans(value, hashes=(), expected_digits=0, raw_forms=forms)


def is_supported_multi_field_totp_code(value: str) -> bool:
    canonical = strip_multi_field_totp_code_separators(value)
    return len(value) <= 8 * len(canonical) and re.fullmatch(r"[0-9A-Za-z]+", canonical) is not None


def normalize_multi_field_totp_code(
    value: str | None, expected_digits: int | None = None, *, task_id: str | None = None
) -> str | None:
    if value is None:
        return None
    normalized = strip_multi_field_totp_code_separators(value)
    forms = register_multi_field_totp_candidate(value, task_id=task_id, for_multi_field=True)
    context = current()
    if context is not None and (candidate_task_id := task_id or context.task_id):
        context.multi_field_totp_prompt_values.setdefault(candidate_task_id, builtins.set()).update(forms)
    if not is_supported_multi_field_totp_code(value) or (
        expected_digits is not None and len(normalized) != expected_digits
    ):
        context = current()
        if context is not None and (candidate_task_id := task_id or context.task_id):
            context.multi_field_totp_rejected_candidates.setdefault(candidate_task_id, builtins.set()).update(forms)
        LOG.info(
            "Multi-field OTP code unavailable",
            reason="unsupported_code_format",
            task_id=context.task_id if context else None,
            workflow_run_id=context.workflow_run_id if context else None,
            step_id=context.step_id if context else None,
        )
        return None
    return normalized


def mask_multi_field_totp_data(value: Any, *, task_id: str | None = None) -> Any:
    context = current()
    task_id = task_id or (context.task_id if context else None)
    if task_id not in multi_field_totp_masking_task_ids():
        return value
    hashes, digits, forms = _multi_field_totp_mask_context(task_id)

    def mask(item: Any) -> Any:
        if isinstance(item, str):
            return mask_multi_field_totp_text(item, hashes=hashes, expected_digits=digits, raw_forms=forms)
        if isinstance(item, dict):
            return {key: mask(child) for key, child in item.items()}
        if isinstance(item, list):
            return [mask(child) for child in item]
        if isinstance(item, tuple):
            return tuple(mask(child) for child in item)
        return item

    return mask(value)


def redact_multi_field_totp_element_data(element_data: dict[str, Any]) -> dict[str, Any]:
    """Copy element metadata while removing non-empty values from it and its descendants."""
    redacted = dict(element_data)
    attributes = element_data.get("attributes")
    if isinstance(attributes, dict):
        redacted["attributes"] = dict(attributes)
        if attributes.get("value") not in (None, ""):
            redacted["attributes"]["value"] = "*"
    children = element_data.get("children")
    if isinstance(children, list):
        redacted["children"] = [
            redact_multi_field_totp_element_data(child) if isinstance(child, dict) else child for child in children
        ]
    return redacted


def action_for_multi_field_totp_persistence(action: Action, one_time_codes: Collection[str] = ()) -> Action:
    """Return the persisted copy of an action; the live action must stay unmarked for execution and policy."""
    text = action.text.strip() if action.action_type == ActionType.INPUT_TEXT and action.text else ""
    context = current()
    in_parts = context.typed_codes_in_parts.get(action.task_id or "") if context is not None else None
    if text and (text in one_time_codes or (in_parts and in_parts.real_part(text, action.element_id))):
        action = action.model_copy(update={"totp_code_required": True})
    timing_info = action.totp_timing_info
    if not timing_info or not timing_info.get("is_totp_sequence"):
        return action

    updates: dict[str, Any] = {
        "totp_timing_info": {
            key: timing_info[key]
            for key in ("is_totp_sequence", "action_index", "box_element_ids", "code_source")
            if key in timing_info
        },
    }
    if action.skyvern_element_data is not None:
        updates["skyvern_element_data"] = redact_multi_field_totp_element_data(action.skyvern_element_data)
    if action.input_or_select_context is not None:
        updates["input_or_select_context"] = action.input_or_select_context.model_copy(
            update={
                key: "Entered a one-time code digit."
                for key, value in action.input_or_select_context.model_dump().items()
                if isinstance(value, str)
            }
        )
    return action.model_copy(update=updates)


LOG = structlog.get_logger()

# Cap on entries kept in `recent_dialog_messages` so a chatty page (e.g. validation
# alerts firing on every keystroke) cannot inflate the next prompt unboundedly.
MAX_RECENT_DIALOG_MESSAGES = 5
# Per-message length cap so a single pathological alert (multi-KB page-stack
# trace, etc.) cannot dominate the prompt budget.
MAX_DIALOG_MESSAGE_CHARS = 500

# Visible stand-in for a value scrubbed from the model's view via hide_from_model.
MODEL_HIDDEN_PLACEHOLDER = "[withheld: sign-in link]"
# The same for characters that can be a part of such a value, where a page shows it in pieces.
MODEL_HIDDEN_PART_PLACEHOLDER = "[withheld: may show part of a hidden value]"
# The same for a whole line, where telling such characters from the page's own text would take too long.
MODEL_HIDDEN_UNCHECKED_PLACEHOLDER = "[withheld: too much text to check for parts of a hidden value]"
# What the model gets instead of a whole text that still shows a hidden password once its escapes are undone.
MODEL_WITHHELD_ESCAPED_TEXT = "[withheld: this text showed a saved password in an escaped form]"
# Where a run's output gives the customer a password that v3 made: the last one typed, and all of them if several.
NEW_ACCOUNT_PASSWORD_KEY = "new_account_password"
NEW_ACCOUNT_PASSWORDS_KEY = "new_account_passwords"
# The record beside a block's extracted information: each password that v3 made there, signed with the server's key.
GENERATED_PASSWORDS_KEY = "generated_passwords"
_GENERATED_PASSWORD_DOMAIN = b"skyvern.task_v3.generated_password.v1"
# The start of the placeholder that a model gets for such a password.
NEW_ACCOUNT_PASSWORD_PLACEHOLDER_PREFIX = "new_account_password_"
# What a saved step shows instead: nobody should be able to take it for the password.
NEW_ACCOUNT_PASSWORD_NOTE = f"[password made by Skyvern: see {NEW_ACCOUNT_PASSWORD_KEY} in the run's output]"


# An apostrophe is legal inside a URL, so it is part of the span; a prose quote is trimmed with the
# other trailing punctuation below.
URL_IN_TEXT = re.compile(r"https?://[^\s<>\"`]+", re.IGNORECASE)
_URL_START = re.compile(r"https?://", re.IGNORECASE)
_TRAILING_URL = re.compile(r"https?://[^\s<>\"`]++\Z", re.IGNORECASE)
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}>'\""
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9a-f]{2}", re.IGNORECASE)
# The two ways to read a text for a part of a hidden value: without spaces (a \0 is a gap that only the screen shows), and
# without any sign, because a page can put a dash of its own between two parts.
_LEFT_OUT = (re.compile(r"[\s\0]+"), re.compile(r"[\W_]+"))
# How many steps one call of `hide_parts_from_model` may take, about a second: a site chooses both its sign-in link and its
# page, and nothing else in the process runs meanwhile.
_PART_CHECK_STEPS = 2_000_000
# How many other words may stand between two words that spell a hidden value together: a label, or a sentence.
_WORDS_BETWEEN_PARTS = 20
_WORD = re.compile(r"[^\W_]+")
# Upper bound on prose punctuation or quotes tried around one URL span, so a page-controlled run of
# punctuation cannot make the pass quadratic.
_MAX_SPAN_CUTS = 8
# The same WHATWG parser validate_fetch_url runs before page.goto, so an echoed URL is compared in the
# exact shape the browser was handed (host case/IDN/IP literal, default port, dot segments, path chars).
_BROWSER_URL = TypeAdapter(AnyHttpUrl)
# Chromium additionally percent-encodes these two path characters that the spec parser keeps raw.
_CHROMIUM_PATH_ESCAPES = str.maketrans({"^": "%5E", "|": "%7C"})
_URL_PATH_RE = re.compile(r"^(?P<prefix>[a-z][a-z0-9+.-]*://[^/?#]*)(?P<path>[^?#]*)", re.IGNORECASE)


def canonical_url(url: str) -> str:
    """The identity of a URL as the browser reports it back: WHATWG-normalized, Chromium path escapes
    applied, percent-escape case folded. Comparison-only; a string the parser rejects is compared as
    written."""
    try:
        normalized = str(_BROWSER_URL.validate_python(url))
    except ValidationError:
        normalized = url
    normalized = _URL_PATH_RE.sub(
        lambda m: m.group("prefix") + m.group("path").translate(_CHROMIUM_PATH_ESCAPES), normalized, count=1
    )
    return _PERCENT_ESCAPE_RE.sub(lambda m: m.group(0).upper(), normalized)


def opaque_url_echo_forms(url: str) -> tuple[str, ...]:
    """Every shape a surface can hand back a payload URL in, and so every shape the masker matches: as
    minted, as the browser canonicalises it, and either one entity-escaped for HTML."""
    canonical = canonical_url(url)
    return tuple(dict.fromkeys((url, html.escape(url, quote=False), canonical, html.escape(canonical, quote=False))))


def opaque_url_echo_window(urls: Iterable[str]) -> int:
    """The longest text the masker recognises as one payload URL, in UTF-16 code units so a JS slice()
    measures it the same way; the slack covers the punctuation a span search trims around it."""
    return _echo_window(form for url in urls for form in opaque_url_echo_forms(url))


def _echo_window(forms: Iterable[str]) -> int:
    return max((len(form.encode("utf-16-le")) // 2 for form in forms), default=0) + 16


def _uncounted(steps: int) -> None:
    pass


def _steps_to_read(url: str) -> int:
    """At most how many steps of `hide_parts_from_model` it takes `canonical_url` to read ``url``."""
    return 20 + len(url) * (1 if url.isascii() else 3)


def _mask_url_span(
    raw: str, canonical: dict[str, str], window: int, form_lengths: frozenset[int], spend: Callable[[int], None]
) -> str:
    """Rewrite every payload ref inside one URL-shaped span. Iterative and window-bounded, so a page
    that glues thousands of refs with quotes costs linear time and no stack."""
    quotes = [i for i, ch in enumerate(raw) if ch == "'"]
    out: list[str] = []
    pos = 0
    # Scheme-only search: matching the greedy span regex from each offset would rescan the tail.
    while (match := _URL_START.search(raw, pos)) is not None:
        start = match.start()
        out.append(raw[pos:start])
        spend(20 + len(form_lengths) // 10)
        # Candidate ends, longest first: the window edge and each quote in it (a ref that extends past a
        # quote wins over a ref that is its prefix; a ref whose own path holds many quotes is found from
        # the last few), each with a bounded amount of trailing punctuation trimmed.
        limit = min(len(raw), start + window)
        first, last = bisect_left(quotes, start), bisect_right(quotes, limit)
        stops = {*quotes[first : first + _MAX_SPAN_CUTS], *quotes[max(first, last - _MAX_SPAN_CUTS) : last], limit}
        # A ref can run straight into a character that is legal inside a URL (observe's `value|text`), where
        # no delimiter marks its end; the length of each form it is echoed in does.
        ends: builtins.set[int] = {start + length for length in form_lengths if start + length <= limit}
        for stop in stops:
            floor = stop
            while floor > start and (raw[floor - 1] in _URL_TRAILING_PUNCTUATION or raw[floor - 1] <= " "):
                floor -= 1
            spend((stop - floor) // 5)
            ends.update((stop, *range(floor, min(stop, floor + _MAX_SPAN_CUTS))))
        token = None
        for stop in sorted(ends, reverse=True):
            # The URL parser strips a trailing control character or space, so a span ending in one would
            # compare equal to the ref and the token would swallow it (a clip span's NUL).
            if stop <= start or raw[stop - 1] <= " ":
                continue
            span = raw[start:stop]
            # A span lifted out of HTML carries entity-escaped separators (&amp;); a ref never does, so
            # only the text side is decoded, and only after the raw span failed to match.
            for candidate in dict.fromkeys((span, html.unescape(span) if "&" in span else span)):
                spend(_steps_to_read(candidate))
                token = canonical.get(canonical_url(candidate))
                if token is not None:
                    break
            if token is not None:
                out.append(token)
                pos = stop
                break
        else:
            out.append(raw[start])
            pos = start + 1
    out.append(raw[pos:])
    return "".join(out)


def _replaced_in_strings(value: Any, replacements: Mapping[str, str]) -> Any:
    """``value`` with each key of ``replacements`` replaced in every string inside it; itself if there are none."""
    if not replacements:
        return value
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value
    if isinstance(value, dict):
        return {
            _replaced_in_strings(key, replacements): _replaced_in_strings(item, replacements)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_replaced_in_strings(item, replacements) for item in value]
    if isinstance(value, tuple):
        return tuple(_replaced_in_strings(item, replacements) for item in value)
    return value


def mask_opaque_urls_in_text(
    text: str, refs: dict[str, str], *, cut: bool = False, spend: Callable[[int], None] = _uncounted
) -> str:
    """Replace every occurrence of a known payload signed-URL in ``text`` with its opaque token — the
    inverse of resolving that token. Masking is by PROVENANCE (membership in ``refs``), never URL
    shape, so a live-page URL the model must reason about is untouched even when it is itself
    signing-shaped (a ``?gclid=``/``?token=`` landing page). ``refs`` maps token -> real URL (the
    OpaqueUrlRefs.refs shape). ``cut`` says the text may have been cut short before it got here: a trailing
    URL that is the head of a ref is then dropped, since the caller already marks the text as cut. ``spend`` is
    told the steps of each loop. Same object when nothing matches."""
    if not refs:
        return text
    spend(sum(2 + len(url) // 100 for url in refs.values()) + len(refs) * len(text) // 250)
    masked = text
    # Longest URL first so a payload URL that is a prefix of another is not partially rewritten.
    for token, url in sorted(refs.items(), key=lambda item: len(item[1]), reverse=True):
        # A URL rendered inside HTML (get_html) has its query separators entity-encoded (& -> &amp;),
        # so a multi-parameter presigned URL never matches its raw form there; match the escaped form
        # too. Plain-text surfaces carry only the raw form, where html.escape is a no-op.
        for variant in dict.fromkeys((url, html.escape(url, quote=False))):
            if variant in masked:
                masked = masked.replace(variant, token)
    # The browser reports a payload URL back in canonical form (page.url adds the "/" path, drops a
    # default port, punycodes a host), which no exact substring pass can anticipate; compare each
    # URL-shaped span of the text by canonical identity, still membership-only.
    if not URL_IN_TEXT.search(masked):
        return masked
    spend(sum(map(_steps_to_read, refs.values())))
    canonical = {canonical_url(url): token for token, url in refs.items()}
    forms = [form for url in refs.values() for form in opaque_url_echo_forms(url)]
    window = _echo_window(forms)
    form_lengths = frozenset(len(form) for form in forms)
    rewritten = URL_IN_TEXT.sub(lambda m: _mask_url_span(m.group(0), canonical, window, form_lengths, spend), masked)
    if cut and (tail := _TRAILING_URL.search(rewritten)) is not None:
        # Dropped, not masked: a head cannot say which object it was cut from, and a token would claim one.
        # It can be glued behind another URL (observe's `value|text`), so every start in the span is tried.
        for head in _URL_START.finditer(tail.group(0)):
            if _is_ref_head(tail.group(0)[head.start() :], forms):
                rewritten = rewritten[: tail.start() + head.start()]
                break
    return masked if rewritten == masked else rewritten


def _is_ref_head(head: str, forms: list[str]) -> bool:
    """``head`` is the start of a ref and runs past its host; a shorter head names nothing on that host."""
    folded = head.casefold()
    for form in forms:
        if not form.casefold().startswith(folded):
            continue
        try:
            split = urlsplit(form)
        except ValueError:
            continue
        if len(head) > len(f"{split.scheme}://{split.netloc}"):
            return True
    return False


def _unwired_authority() -> RuntimeOriginAuthority:
    # Same deferred-import reason as the TYPE_CHECKING block above: the policy core pulls the action
    # models, which this module must not import at module load.
    from skyvern.forge.sdk.browser_action_policy import UNWIRED_AUTHORITY

    return UNWIRED_AUTHORITY


class DialogEntry(TypedDict):
    type: str
    message: str
    count: int


RunArm = Literal["treatment", "control", "unrandomized"]


class EnrichTreeMode(StrEnum):
    CONTROL = "control"
    ENRICHED_TREE = "enriched_tree"
    ENRICHED_TREE_NO_IMAGES = "enriched_tree_no_images"
    ENRICHED_TREE_NO_IMAGES_FALLBACK = "enriched_tree_no_images_fallback"


def parse_enrich_tree_mode(value: Any) -> EnrichTreeMode:
    if isinstance(value, EnrichTreeMode):
        return value
    if isinstance(value, str):
        try:
            return EnrichTreeMode(value)
        except ValueError:
            LOG.warning("Unknown enrich_tree mode value, defaulting to control", enrich_tree_mode=value)
    return EnrichTreeMode.CONTROL


@dataclass
class PendingFileChooserListener:
    page: Page
    file_paths: list[str] | str
    handler: Callable[[FileChooser], Any] | None = None
    triggered: bool = False

    def cleanup(self) -> None:
        if self.handler is not None:
            try:
                self.page.remove_listener("filechooser", self.handler)
            except Exception:
                LOG.debug("Failed to remove filechooser listener during cleanup", exc_info=True)
            self.handler = None


@dataclass(slots=True)
class EgressConnectOutcomes:
    """For one host, the time.monotonic() of the latest CONNECT the upstream proxy answered with a target connect
    timeout, and of the latest CONNECT to it that ended any other way."""

    target_timeout_at: float | None = None
    other_at: float | None = None


@dataclass(slots=True)
class EgressConnectRecord:
    """Per host, what the run's own egress proxy last saw its upstream answer to a CONNECT, least recently touched host
    first, and the newest time.monotonic() of any host dropped to keep it bounded."""

    hosts: dict[str, EgressConnectOutcomes] = field(default_factory=dict)
    evicted_through: float | None = None
    # Which upstream exit the hosts above were seen through. A launch that draws another exit starts a new record.
    exit_key: tuple[str | int | None, ...] | None = None


def compute_org_age(created_at: datetime.datetime | None, *, now: datetime.datetime | None = None) -> int | None:
    """Whole days since the organization was created, or None for a missing or invalid timestamp."""
    if not isinstance(created_at, datetime.datetime):
        return None
    reference = now or datetime.datetime.now(datetime.timezone.utc)
    created = created_at if created_at.tzinfo else created_at.replace(tzinfo=datetime.timezone.utc)
    reference = reference if reference.tzinfo else reference.replace(tzinfo=datetime.timezone.utc)
    return max(0, (reference - created).days)


def _file_identity(path: str) -> tuple[int, int, int, int]:
    stat = os.stat(path)
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _receipt_digest(path: str, identity: tuple[int, int, int, int], stop: threading.Event) -> str | None:
    """SHA-256 of ``path`` while it still has ``identity`` from before the read to after it; None once stopped."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as file:
            opened = os.fstat(file.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != identity:
                return None
            while not stop.is_set() and (chunk := file.read(1024 * 1024)):
                digest.update(chunk)
        if stop.is_set() or _file_identity(path) != identity:
            return None
    except OSError:
        return None
    return digest.hexdigest()


class PageReloadRequest(Protocol):
    """One producer's request to reload one page document, which may stop standing before it is carried out."""

    def pin(self) -> Page | None:
        """The page to reload, or None once it is gone."""

    async def still_wanted(self, page: Page) -> bool:
        """Whether the reload still stands; awaited right before it is dispatched."""


def _without_spaces(text: str) -> str:
    return "".join(text.split())


def _split_at(whole: str, text: str) -> list[str]:
    """``text`` split wherever it shows ``whole``, with any spaces in it: every second item is a place that shows it."""
    said, cuts = _without_spaces(text), [0]
    at = said.find(whole)
    places = [i for i, char in enumerate(text) if not char.isspace()] if at >= 0 else []
    while at >= 0:
        cuts += [places[at], places[at + len(whole) - 1] + 1]
        at = said.find(whole, at + len(whole))
    return [text[start:end] for start, end in zip(cuts, [*cuts[1:], len(text)])]


class _TooMuchToCheck(Exception):
    pass


def _words_that_spell(
    words: Iterable[str],
    spelled: Mapping[str, str],
    holders: Mapping[str, Mapping[str, Sequence[int]]],
    spend: Callable[[int], None],
) -> Iterator[tuple[str, int]]:
    """Each of ``words``, by its number, that can spell a value together with others: in any order if each has two letters
    or more, else in their own, with at most _WORDS_BETWEEN_PARTS other words between two of them. ``holders`` has the
    values that hold each one to three letters, and where."""
    places: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for k, word in enumerate(words):
        for value, held_at in holders.get(word[:3], {}).items():
            found = [(k, at, at + len(word)) for at in held_at if spelled[value].startswith(word, at)]
            spend(1 + len(held_at) // 12 + 5 * len(found))
            places[value] += found

    def reached(steps: Iterable[tuple[int, int, int]], start: int) -> Iterator[tuple[int, int, int]]:
        """Each of ``steps``, as (word, from, to), that a chain of them leads to from ``start``."""
        last: dict[int, int] = {}
        for _, same_word in groupby(steps, itemgetter(0)):
            on = [
                (k, a, b)
                for k, a, b in same_word
                if a == start or a in last and abs(k - last[a]) <= _WORDS_BETWEEN_PARTS + 1
            ]
            last.update((b, k) for k, _, b in on)
            yield from on

    for value, steps in places.items():
        length = len(spelled[value])
        ends = {(k, a, b) for k, b, a in reached([(k, b, a) for k, a, b in reversed(steps)], length)}
        yield from {(value, step[0]) for step in reached(steps, 0) if step in ends}
        longer = {(a, b) for _, a, b in steps if b > a + 1}
        starts, stops = {0}, {length}
        for a, b in sorted(longer):
            if a in starts:
                starts.add(b)
        for a, b in sorted(longer, key=itemgetter(1), reverse=True):
            if b in stops:
                stops.add(a)
        yield from {(value, k) for k, a, b in steps if (a, b) in longer and a in starts and b in stops}


def _parts_shown(
    said: str,
    edges: Iterable[int],
    spelled: Mapping[str, str],
    holders: Mapping[str, Mapping[str, Sequence[int]]],
    among: Container[str],
    spend: Callable[[int], None],
) -> Iterator[tuple[str, int, int]]:
    """Where ``said`` shows three characters or more that can be a part cut from a value in ``among``: from an edge, or
    from where the value begins, to another edge, or to where it ends; the longest from each. What stands beside a part
    stands at an edge too. ``holders`` has the values that hold each three characters, and where."""
    todo = [*edges]
    known = {*todo}
    for edge in todo:
        for step, first in ((1, said[edge : edge + 3]), (-1, said[max(edge - 3, 0) : edge])):
            found = holders.get(first, {}) if len(first) == 3 else {}
            spend(1 + len(found))
            for value, starts in found.items():
                whole, end, far = spelled[value], edge, edge + 3 * step
                # How far each place in the value that reads like the part so far is from the part's place in the text.
                shifts = [start - min(edge, far) for start in starts] if value in among else []
                while shifts and 0 <= far <= len(said):
                    spend(1 + len(shifts) // 4)
                    if far in known or (len(whole) if step > 0 else 0) - far in shifts:
                        end = far
                        if far not in known:
                            known.add(far)
                            todo.append(far)
                    i = far if step > 0 else far - 1
                    shifts = [shift for shift in shifts if whole[i + shift : i + shift + 1] == said[i : i + 1]]
                    far += step
                if end != edge:
                    yield value, min(edge, end), max(edge, end)


@dataclass
class SkyvernContext:
    request_id: str | None = None
    organization_id: str | None = None
    organization_name: str | None = None
    org_default_llm_key: str | None = None
    org_default_secondary_llm_key: str | None = None
    # True once the run's agent, task, or workflow model replaced the handlers; model experiments leave it False.
    run_llm_override_applied: bool = False
    # Whole days since the organization was created, stamped wherever organization_id and
    # organization_name are set from a loaded organization. A log field only, never a metric tag.
    org_age: int | None = None
    task_id: str | None = None
    step_id: str | None = None
    engine: RunEngine | None = None
    # A browser block on a computer-use engine: its model drives the page, also when the run holds a desktop machine.
    computer_use_on_page: bool = False
    typing_block: TypingBlock | None = field(default=None, repr=False, compare=False)
    workflow_id: str | None = None
    workflow_permanent_id: str | None = None
    workflow_run_id: str | None = None
    otp_request_id: str | None = None
    requested_by: str | None = None
    root_workflow_run_id: str | None = None
    task_v2_id: str | None = None
    max_steps_override: int | None = None
    browser_session_id: str | None = None
    # Immutable lease identity returned by the successful PBS begin_session call. Consumers carry
    # both values forward; they never reconstruct ownership from mutable task or session rows.
    browser_session_runnable_id: str | None = None
    browser_session_runnable_generation_id: str | None = None
    # Set only by run_sdk_action when it mints a bookkeeping run for a standalone action. A minted
    # run never begins the browser session, so it must not be presented as the expected owner.
    workflow_run_is_synthetic: bool = False
    # Set by run_sdk_action for EVERY inline action, whether it minted the run or the caller supplied an
    # existing (possibly already-terminal) run id. The browser is driven directly by the caller across
    # calls, so a run-scoped external allocation under it must never be an owner-terminal early-reap
    # input — unlike workflow_run_is_synthetic, this stays true for the supplied-run reuse path too.
    is_sdk_inline_action: bool = False
    # Set by run_sdk_action when the route itself minted this run, on this call or an earlier one whose run id the
    # client sent back; only that run's completed status is bookkeeping rather than a stop for its blocks.
    workflow_run_minted_by_sdk_action: bool = False
    # The task id under which an inline action's network traffic is recorded. A block inside the action changes task_id.
    recorded_task_id: str | None = None
    # The open browser that records it. It is kept here because the browser manager can have another one for the run, or
    # none, when the action ends its recording.
    recorded_browser_state: BrowserState | None = field(default=None, repr=False, compare=False)
    # The address of the tab that an inline action of the hosted MCP server works in, and that tab once it is found.
    # Requests at the same moment share one browser state, so its own selection can't hold them.
    inline_action_url: str | None = field(default=None, repr=False)
    inline_action_page: Page | None = field(default=None, repr=False, compare=False)
    # While a run holds the session, its own tab stays in front.
    inline_action_keeps_front: bool = False
    browser_runtime: str | None = None
    browser_address_is_server_assigned: bool = False
    browser_health: BrowserHealth = field(default_factory=BrowserHealth)
    tz_info: ZoneInfo | None = None
    run_id: str | None = None
    copilot_session_id: str | None = None
    # Set only by the in-process copilot block-test path, on that run's own context. A dispatched
    # run's context is rebuilt on the worker and never carries it, so runner selection can tell the
    # two apart instead of inferring it from a process-wide capability.
    ember_inline_execution: bool = False
    # The CodeBlock arm the rollout assigned this run to ("secure_runner" / "legacy_in_process"),
    # stamped only on an authoritative flag/pin verdict so log lines can be grouped by arm for an
    # unbiased secure-vs-legacy comparison. Left None when no genuine assignment was made (no browser
    # session, provider unreachable) so a degraded provider never biases the legacy arm.
    codeblock_execution_path: str | None = None
    # The driver's navigation error code for a task whose failure was handled rather than raised,
    # keyed by task id. Keyed rather than last-one-wins because one browser state serves every block
    # in a run: a later block that fails without navigating must not inherit an earlier block's code.
    task_nav_error_codes: dict[str, str] = field(default_factory=dict)
    task_limits_reached: dict[str, LimitReached] = field(default_factory=dict)
    download_failure_reasons: dict[str, list[str]] = field(default_factory=dict)
    download_failure_reasons_by_key: dict[str, dict[str, list[str]]] = field(default_factory=dict, repr=False)
    # The browser reports every refused CONNECT as the same tunnel failure; this keeps the upstream's own answers.
    egress_connect_outcomes: EgressConnectRecord = field(default_factory=EgressConnectRecord)
    navigation_goal: str | None = None
    navigation_payload: dict[str, Any] | list | str | None = None
    complete_criterion_is_untrusted: bool = False
    download_suffix: str | None = None
    # Explicit download_timeout of the task block or task now running; the browser download listener
    # reads it when a download starts, so it also covers the initial navigation and a relaunched browser.
    download_timeout: float | None = None
    residential_download_interrupted_task_ids: set[str] = field(default_factory=builtins.set)
    download_completed_task_ids: set[str] = field(default_factory=builtins.set)
    # Keep source names with exact CDP targets; finalization must not infer provenance from affixes.
    download_suffix_applied_files: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)
    # Files Skyvern finished writing or renaming under a configured download name, by resolved path: org, run, the
    # file's identity and the SHA-256 of the bytes named. Any later change to the file voids the receipt.
    configured_downloads: dict[str, tuple[str | None, str, tuple[int, int, int, int], str]] = field(
        default_factory=dict, repr=False
    )
    totp_codes: dict[str, str | None] = field(default_factory=dict)
    # Polled codes placed in totp_codes that no plan has typed yet. Only the single-field polling
    # path records one, so every other producer keeps the historical discard-after-planning behavior.
    unconsumed_otp_codes: dict[str, UnconsumedOTPCode] = field(default_factory=dict, repr=False)
    # Each task's typed code while the plan that got invented characters for it runs.
    typed_codes_in_parts: dict[str, TypedCodeInParts] = field(default_factory=dict, repr=False)
    seed_generated_totp_values: dict[str, set[str]] = field(default_factory=dict, repr=False)
    multi_field_totp: dict[str, MultiFieldTotpAttempt] = field(default_factory=dict)
    multi_field_totp_rejections: dict[str, MultiFieldTotpRejection] = field(default_factory=dict)
    multi_field_totp_mask_values: dict[str, set[str]] = field(default_factory=dict, repr=False)
    multi_field_totp_prompt_values: dict[str, set[str]] = field(default_factory=dict, repr=False)
    multi_field_totp_artifact_fingerprints: dict[str, tuple[frozenset[str], tuple[tuple[frozenset[str], int], ...]]] = (
        field(default_factory=dict, repr=False)
    )
    multi_field_totp_rejected_candidates: dict[str, set[str]] = field(default_factory=dict, repr=False)
    external_otp_uses: dict[str, ExternalOTPUse] = field(default_factory=dict)
    active_credential_parameter_key: str | None = None
    log: list[dict] = field(default_factory=list)
    hashed_href_map: dict[str, str] = field(default_factory=dict)
    # builtins.set, not set: the module-level `set` context setter below shadows the
    # builtin for anything that resolves the name after import.
    downloaded_pdf_sources: set[str] = field(default_factory=builtins.set)
    # Per-task secret values (e.g. a resolved verification code) to scrub from artifacts/logs. Task-
    # scoped so bare tasks with no workflow-run context are still redacted; unioned into
    # WorkflowContextManager.get_secret_values_for_run, which both redaction consumers read.
    runtime_secret_values: set[str] = field(default_factory=builtins.set)
    # Copilot credential values this request filled or scrubbed with. Its log lines and span exceptions
    # scrub them at any length, while other sessions' values reach its log lines only above a length floor.
    ember_scrub_values: set[str] = field(default_factory=builtins.set, repr=False)
    # Subset of runtime_secret_values that must also never reach the model's own view of tool
    # output (e.g. a magic sign-in link), as opposed to values the model needs to read (e.g. a TOTP
    # code) that are only scrubbed from artifacts/logs.
    model_hidden_values: set[str] = field(default_factory=builtins.set)
    # Each model_hidden_values entry's escaped spellings, built once when the value is registered.
    model_hidden_escaped: dict[str, EscapedSecret] = field(default_factory=dict, repr=False)
    # A sign-in link was opened. A page can echo any piece of it in a request's address, so none is shown any more.
    holds_sign_in_link: bool = False
    # A press or a pick that nobody could read or confirm can hold the value of a Redacted or Secret input. The page
    # then has no cover for it, so the run stores no more pictures.
    picture_can_show_hidden_value: bool = False
    # Values whose decoded showing withholds the whole text (a saved login's passwords on a confined run).
    model_withheld_when_decoded: set[str] = field(default_factory=builtins.set, repr=False)
    # Signed payload URLs the v3 loop minted opaque tokens for (token -> real URL, mirroring
    # OpaqueUrlRefs.refs). Applied to every model-facing tool result by hide_from_model so a resolved
    # ref never re-enters the transcript verbatim. Keyed by membership, never URL shape. Replaced whole
    # per task on the assumption blocks run sequentially; a parallel block type must single-flight
    # this like workflow_block_engine_lock or one task's refs stomp another's mid-flight.
    opaque_url_refs: dict[str, str] = field(default_factory=dict)
    # Placeholder -> the password v3 made for an account. Kept for the whole run: a later block may sign in with it.
    new_account_passwords: dict[str, str] = field(default_factory=dict, repr=False)
    # Of these, the placeholders of passwords for accounts that this run creates.
    sign_up_passwords: set[str] = field(default_factory=builtins.set, repr=False)
    # Placeholder -> the site where that password was typed first, which is the site of its account.
    new_account_password_sites: dict[str, str] = field(default_factory=dict, repr=False)
    refresh_working_page: bool = False
    # A reload one producer asked for and owns, separate from the shared flag above; never serialized or shown.
    page_reload_request: PageReloadRequest | None = field(default=None, repr=False, compare=False)
    # Empty-page recovery: the step whose plan was replaced by an internal-recovery
    # ClosePageAction, and a per-task consecutive-attempt counter that caps recovery at 3.
    empty_page_recovery_step_id: str | None = None
    empty_page_recovery_attempts: dict[str, int] = field(default_factory=dict)
    frame_index_map: dict[Frame, int] = field(default_factory=dict)
    dropped_css_svg_element_map: dict[str, bool] = field(default_factory=dict)
    max_screenshot_scrolls: int | None = None
    browser_container_ip: str | None = None
    browser_container_task_arn: str | None = None
    feature_flag_entries: dict[str, bool | str | None] = field(default_factory=dict)
    # Absolute event-loop time the run body's elapsed-time budget expires, set alongside the
    # asyncio.timeout that enforces it. None when nothing is enforcing one. Read by work that
    # may block for a long time, so it can give up and return rather than be cancelled — a
    # cancellation propagates as BaseException and skips handlers that degrade gracefully.
    max_elapsed_deadline: float | None = None

    # feature flags
    enable_page_ready_wait: bool = False
    use_prompt_caching: bool = False
    cached_static_prompt: str | None = None
    cached_task_prompt: str | None = None
    vertex_cache_name: str | None = None  # Vertex AI cache resource name for explicit caching
    vertex_cache_key: str | None = None  # Logical cache key (includes variant + llm key)
    vertex_cache_variant: str | None = None  # Variant identifier used when creating the cache
    prompt_caching_settings: dict[str, bool] | None = None
    # Set by the agent step before it builds its prompt; prompt-build sites read it to apply the lean
    # element-tree transforms. Paths that never run an agent step keep rendering the full tree.
    enable_lean_element_tree: bool = False
    # PRESERVE_TRANSIENT_UI_CAPTURE experiment arm, resolved per run. Tri-state: True=treatment
    # (suppress a scroll that would dismiss an open transient popup), False=control (shadow-detect
    # only), None=off (undefined/no-provider/error -> current scrolling behavior).
    preserve_transient_ui_capture: bool | None = None
    # Pinned once resolve_transient_ui_capture_arm resolves the arm (including off/None), so a TTL
    # expiry or mid-run flag ramp cannot flip the arm later in the same run.
    preserve_transient_ui_capture_resolved: bool = False
    # Single-flight the first-use provider resolution when parallel blocks/branches share one
    # context, so it is queried at most once per run (mirrors slim_output_variant_lock).
    preserve_transient_ui_capture_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Count of CONSECUTIVE agent-step captures the treatment arm has suppressed scrolling on. Co-owned
    # by the two agent-step capture sites — the agent-step scrape (scrape_web_unsafe with
    # allow_transient_ui_suppression=True) and the post-action screenshot
    # (record_artifacts_after_action) — via decide_transient_ui_suppression: incremented when a
    # capture suppresses, reset to 0 when a qualifying popup is not detected, and frozen at the cap
    # while a stale expanded trigger keeps matching so later captures fall back to legacy scrolling.
    # Both sites for a run run sequentially, so the read-modify-write needs no lock; verification /
    # extraction / error-detection scrapes never touch it.
    transient_ui_consecutive_suppressions: int = 0
    # WORKFLOW_TASK_V3_AB arm, resolved once per workflow run: the engine every default-engine
    # task block of that run dispatches to, or None for control.
    workflow_block_engine_override: RunEngine | None = None
    # Why that arm, as the resolver decided it: the route reason, the billing tier it bucketed on and
    # the new-workflow rollout resolution. Pinned so the run's terminal telemetry reports the values
    # the experiment used instead of reading them again at finalize time; None until a run resolves.
    workflow_block_engine_arm_decision: WorkflowBlockEngineArmDecision | None = None
    # The workflow run the override above was resolved for. A nested execution sharing this context
    # (an inline child workflow run) has its own id and its own definition, so it must re-resolve
    # rather than inherit an arm that was never checked against its blocks.
    workflow_block_engine_resolved_run_id: str | None = None
    # Single-flight the first-use provider resolution when parallel branches share one context.
    workflow_block_engine_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    enrich_tree_mode: EnrichTreeMode = EnrichTreeMode.CONTROL
    step_retry_index: int = 0
    # Task V3 run arms by flag: (run id the arm was resolved for, arm), resolved once per run; a nested execution
    # with a different id re-resolves. Written and read only through skyvern.forge.taskv3.run_arms.
    run_arms: dict[str, tuple[str, RunArm]] = field(default_factory=dict)
    run_arms_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # (run id, whether the agent-skills flag is on for it), asked once per run so that every block gets one answer.
    task_v3_skills_enabled: tuple[str, bool] | None = None

    # Run-level SLIM_LLM_OUTPUT_PROMPTS assignment, resolved once by slim_llm_output.
    # The lock makes first-use resolution single-flight under parallel prompt builds.
    slim_output_variant_assigned: str | None = None
    slim_output_variant_resolved: bool = False
    slim_output_variant_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # Trigger type of the enclosing workflow run (manual/api/scheduled/webhook).
    # Routed through SkyvernContext so non-API entry points (workers, scripts) can populate it
    # without taking a dependency on the public-API request shape.
    trigger_type: WorkflowRunTriggerType | None = None

    # Screenshot attribution: set by the agent before calling scrape so the
    # scraper can tag screenshot spans with the originating workflow phase
    # and whether the LLM will consume the screenshots.
    scrape_trigger: str | None = None
    scrape_screenshots_consumed: bool | None = None
    # When true, downstream LLM handler selection may swap the resolved handler to a
    # flex-tier router. Cloud sets this at run boot via a PostHog flag for non-UI runs;
    # OSS keeps it False because OSS has no flex routers registered.
    use_flex_llm_routing: bool = False

    # script run context
    code_version: int | None = None
    script_id: str | None = None
    script_revision_id: str | None = None
    action_order: int = 0
    prompt: str | None = None
    # Workflow block label of the cached block now running; step notes are keyed by it.
    cached_block_label: str | None = None
    parent_workflow_run_block_id: str | None = None
    workflow_run_block_id: str | None = None
    loop_metadata: dict[str, Any] | None = None
    active_loop_label: str | None = None
    loop_internal_state: dict[str, Any] | None = None
    loop_output_values: list[list[dict[str, Any]]] | None = None
    script_run_parameters: dict[str, Any] = field(default_factory=dict)
    script_mode: bool = False
    is_static_script: bool = False
    sensitive_values: set[str] = field(default_factory=builtins.set)
    ai_mode_override: str | None = None
    script_llm_call_count: int = 0
    last_classify_result: str | None = None
    last_classify_meta: dict[str, Any] | None = None
    current_step_actions: list[dict[str, Any]] | None = None
    skip_complete_verification: bool = False

    # Set by ValidationBlock.execute() for the duration of the block so the prompt builder
    # can drop page DOM/URL/screenshots from the validation prompt. Restored after the block.
    validation_without_page_information: bool = False

    # v3 agentic reviewer — per-run cumulative budget. Initialized at workflow
    # run start for v3-cohort workflows; None for v2-cohort runs. SKY-7676.
    v3_run_budget: RunBudget | None = None

    # magic link handling
    # task_id is the key, page is the value
    # we only consider the page is a magic link page in the same task scope
    # for example, login block has a magic link page,
    # but it will only be considered as a magic link page in the login block scope
    # next blocks won't consider the page as a magic link page
    magic_link_pages: dict[str, Page] = field(default_factory=dict)

    # Exact popup Page objects opened by a download click, keyed by the task that opened them. A
    # download credited after the action seam returns (the CDP monitor / file-scan task lifecycle,
    # which never fires a Playwright popup download event) can then close the never-committed marker
    # popup it stranded. Task-keyed and dropped on task teardown so a claim never leaks into a later
    # task/run/persistent-session scope.
    download_popup_claims: dict[str, list[Page]] = field(default_factory=dict)

    # Capture survives action return, but stops before the next action can create unrelated Pages.
    download_popup_context_listeners: dict[str, list[tuple[Any, Callable[[Any], None]]]] = field(default_factory=dict)

    # Reservations outlive capture until durable credit, intentional adoption, or terminal cleanup.
    download_popup_late_candidates: dict[str, list[Page]] = field(default_factory=dict)

    # A dispatched-then-failed action's reservations are not released inline (the browser effect may
    # still credit a download after the action seam returns). The pre-action snapshot is stashed here
    # and the release is deferred to the next durable-credit seam, applied only if no credit arrived.
    pending_download_reservation_release: dict[str, tuple[tuple[Page, ...], tuple[Page, ...]]] = field(
        default_factory=dict
    )

    # Monotonic time the bounded dead-blank recovery grace STARTED for each exact popup Page, keyed
    # task_id -> id(page). Anchored first-wins at the first eligible blank-page recovery observation (NOT
    # at claim creation): the handler's own post-click wait already spent its separate budget, so recovery
    # must still grant ~one full grace for a late/silent final file. Event-recorded and finally-swept
    # claims get identical recovery-grace semantics; a later recovery call consumes the remaining budget
    # and never restarts it; sibling pages have independent deadlines. id(page) is a safe key because the
    # claim/late-candidate registries strong-reference every keyed Page (no GC-then-reuse while claimed);
    # the entry is dropped the moment the page leaves BOTH registries, so a stale anchor can never outlive
    # its page or resurrect after credit.
    download_popup_recovery_grace_started_at: dict[str, dict[int, float]] = field(default_factory=dict)

    # Snapshot of the download files present when each exact popup Page's claim was FIRST created,
    # keyed task_id -> id(page) -> baseline paths. Dead-blank recovery observation compares a claimed
    # page against ITS OWN baseline, so a file that landed for an earlier action or a sibling page
    # before this page's claim is never miscredited to it (a non-complete block reuses one stale
    # block-level baseline across recursive steps). Strict subordinate of the two Page registries with
    # the same lifecycle as the creation anchor above; never feeds the authoritative block-level
    # credit/finalization baseline.
    download_popup_claim_baseline: dict[str, dict[int, tuple[str, ...]]] = field(default_factory=dict)

    # Exact popup Pages (keyed task_id -> {id(page)}) whose claim baseline was built with a persistent
    # browser-session listing (the download-action path). Dead-blank recovery only unions session files
    # into ITS observation for these pages: a claim WITHOUT a session baseline (the v4 false-click path,
    # which must never do a remote listing) cannot be credited by session-only files, because it has no
    # session reference to tell a genuinely new file from one an earlier action already produced. Strict
    # subordinate of the two Page registries with the same lifecycle as the baseline snapshot above.
    download_popup_claim_session_observed: dict[str, set[int]] = field(default_factory=dict)

    # AUGMENTED session baseline per exact popup Page (task_id -> {id(page): {paths}}). Unlike the
    # first-wins baseline snapshot above, later session observations are UNIONED in: the event-recorded
    # popup claim anchors the stale pre-action session snapshot, but the action-finally resnapshot re-records
    # the same page and augments it, so a session download from an earlier action that settled between the
    # pre-action fetch and this popup's mint is baselined out and cannot be miscredited. Augmentation only
    # ever makes the baseline MORE conservative; a still-pending own download is absent from the later
    # snapshot, so it can still credit during the grace. Local facts stay first-wins in the snapshot above.
    download_popup_claim_session_baseline: dict[str, dict[int, set[str]]] = field(default_factory=dict)

    # Exact popup Pages (task_id -> {id(page)}) claimed together in a MULTI-popup action-finally delta
    # sweep -- the only place a batch of same-action siblings is discovered at one instant. For these,
    # a new completed file that appears during ONE sibling's dead-blank grace cannot be causally
    # attributed to it rather than a sibling (no file->page mapping exists), so a non-complete recovery
    # must not early-credit-and-close it on that file while its own download may still be in flight; it
    # waits its full grace instead. Strict subordinate of the two Page registries, same lifecycle as the
    # baseline snapshots above. A lone delta popup and the sync/false-click recorders are never marked.
    download_popup_claim_delta_siblings: dict[str, set[int]] = field(default_factory=dict)

    # Tasks whose terminal cleanup has already run its download half -- settle, save, and artifact
    # outcome recording -- so a recovery path can tell "never recorded" from "recorded" without
    # inferring it from the task row. Keyed per task rather than per stack frame because cleanup is
    # also entered from callees (``_execute_task_v3``) whose progress a caller-local flag cannot see.
    cleanup_downloads_recorded_task_ids: set[str] = field(default_factory=builtins.set)

    # parallel verification optimization
    # stores pre-scraped data for next step to avoid re-scraping
    next_step_pre_scraped_data: dict[str, Any] | None = None
    speculative_plans: dict[str, Any] = field(default_factory=dict)
    # Writes that persist the cost of an already-billed speculative LLM call. They are
    # started as background tasks so the completion path doesn't wait on the LLM call,
    # and drained at task clean-up so the write can't be dropped when the run tears down.
    pending_speculative_persist_tasks: list[asyncio.Task] = field(default_factory=list)

    """
    Example output value:
    {"loop_value": "str", "output_parameter": "the key of the parameter", "output_value": Any}
    """
    generate_script: bool = True
    action_ai_overrides: dict[str, dict[int, str]] = field(default_factory=dict)
    action_counters: dict[str, int] = field(default_factory=dict)

    # Track if script generation skipped any actions due to missing data (race condition)
    # Used to determine if finalize regeneration is needed at workflow completion
    script_gen_had_incomplete_actions: bool = False

    # Track task_ids where proactive captcha injection has already been attempted,
    # preventing repeated injection loops when the captcha solver succeeds but the page doesn't change
    proactive_captcha_task_ids: set[str] = field(default_factory=builtins.set)

    # Circuit breaker: consecutive captcha solve timeouts for this workflow run.
    # When this reaches the threshold, further captcha solve attempts are short-circuited.
    consecutive_captcha_timeouts: int = 0

    # Circuit breaker: repeated successful captcha solves for one identity (the solve-budget
    # key below). Bounds a solve-succeeds-repeatedly-but-run-never-advances loop that the
    # timeout counter cannot see. Independent from consecutive_captcha_timeouts above.
    consecutive_captcha_solves: int = 0
    # Solve-budget key (task id + exact page url + concrete solver identity) of the last
    # reliably-successful solve; a solve with a matching key spends one unit of the budget.
    # None means no such solve has run yet. Opaque comparison string only; never log it.
    last_captcha_solve_key: str | None = None
    # Fast-fail latch (task id + exact page url) set when the solve budget above trips, so a retry
    # of the captcha action short-circuits at the entry point before invoking a solver instead of
    # paying another vendor call to re-raise the same failure. Coarser than last_captcha_solve_key
    # (no solver identity — a pre-entry check can't know it without running the detector); a url
    # change re-opens it. None means not latched. Opaque comparison string only; never log it.
    captcha_solve_latch_key: str | None = None
    # Challenge-solve calls recorded per run id in this run's context; the solve ledger's attempt number.
    challenge_solve_attempts: dict[str, int] = field(default_factory=dict)
    # The latest finished solve calls' receipts, oldest first, capped by the solve ledger.
    challenge_solve_receipts: list[ChallengeSolveReceipt] = field(default_factory=list)

    # Browser dialogs captured since the last agent prompt build, surfaced into the
    # next extract-action prompt so the LLM can react to validation rejections.
    recent_dialog_messages: list[DialogEntry] = field(default_factory=list)

    # Per-step prompt token breakdown (SKY-9718). Written by prompt-build sites
    # (prompt_engine.load_prompt_with_elements_tracked + the cached extract-action
    # path in agent.py); read + cleared by the LLM API handler when emitting the
    # "LLM API handler duration metrics" log so the locally-counted prompt size
    # lands alongside the provider's input_tokens / llm_cost on the same row.
    last_prompt_breakdown: dict[str, Any] | None = None

    # Deferred file chooser listener — survives across steps so a popup-intercepted upload
    # can be completed when a subsequent click triggers the actual file chooser.
    pending_file_chooser: PendingFileChooserListener | None = None

    # Browser action firewall (SKY-12873). Bound from the resolved workflow version before the run's
    # browser exists; None means unenrolled, which is the only state standalone SDK actions can be
    # in. Never copied from a parent context — a child workflow binds its own version's policy.
    #
    # Deliberately a plain attribute and not a property: the value must already be resolved before
    # the browser existed, and an accessor would invite lazy loading that reads it mid-run, letting
    # a control-plane replacement change a live run's authority.
    #
    # This is a CEILING, not the complete authority. It answers "is this run protected, and what did
    # an operator authorize at most" — not "what may this action reach right now". A consumer must
    # not treat within-the-enrolled-set as sufficient to allow.
    browser_action_policy: BrowserActionPolicy | None = None

    # What the run may reach *right now* (SKY-12874). The ceiling above says what an operator
    # authorized at most; this says what ADR-0011's task-URL-derived authority grants at this
    # moment, and an origin-gated action needs both.
    #
    # It is UNWIRED_AUTHORITY on every run today, because nothing derives an authority yet:
    # SKY-12883, SKY-12884 and SKY-12886 are the tickets that fill this slot. Until they land, no
    # code in this repository implements ADR-0011's "block until authority is established" or its
    # "permanently invalidate on loss or rotation after a browser context is bound". Enrollment
    # cannot stand in for either — a static origin set never goes missing and never rotates.
    browser_action_authority: RuntimeOriginAuthority = field(default_factory=_unwired_authority)

    # Newest accepted scrape (SKY-12874). Advanced by the scrape itself; actions are stamped with
    # the epoch they were planned under so an observation cannot vouch for a plan built before it.
    browser_observation_epoch: ObservationEpoch | None = None

    # The open-tab list exactly as the planner's prompt rendered it, bound to the epoch it was
    # rendered under (SKY-12875). A SwitchTabAction's tab_index resolves against this record and
    # nothing else; no record, or a record from another epoch, resolves nothing.
    browser_observed_tabs: ObservedTabs | None = None

    def set_enrich_tree_mode(self, mode: Any) -> None:
        self.enrich_tree_mode = parse_enrich_tree_mode(mode)

    def enriched_tree_enabled(self) -> bool:
        return self.enrich_tree_mode != EnrichTreeMode.CONTROL

    def enrich_tree_fallback_active(self, *, retry_index: int | None = None) -> bool:
        effective_retry_index = self.step_retry_index if retry_index is None else retry_index
        return self.enrich_tree_mode == EnrichTreeMode.ENRICHED_TREE_NO_IMAGES_FALLBACK and effective_retry_index > 0

    def llm_screenshots_enabled_for_prompt(
        self,
        *,
        is_vision_fallback_prompt: bool = False,
        retry_index: int | None = None,
    ) -> bool:
        if is_vision_fallback_prompt:
            return True

        mode = self.enrich_tree_mode
        if mode in {EnrichTreeMode.CONTROL, EnrichTreeMode.ENRICHED_TREE}:
            return True
        if mode == EnrichTreeMode.ENRICHED_TREE_NO_IMAGES:
            return False

        effective_retry_index = self.step_retry_index if retry_index is None else retry_index
        return effective_retry_index > 0

    def cleanup_pending_file_chooser(self) -> None:
        if self.pending_file_chooser is not None:
            if not self.pending_file_chooser.triggered:
                LOG.warning("Cleaning up unconsumed pending file chooser listener")
            self.pending_file_chooser.cleanup()
            self.pending_file_chooser = None

    def __repr__(self) -> str:
        return f"SkyvernContext(request_id={self.request_id}, organization_id={self.organization_id}, task_id={self.task_id}, step_id={self.step_id}, workflow_id={self.workflow_id}, workflow_run_id={self.workflow_run_id}, task_v2_id={self.task_v2_id}, max_steps_override={self.max_steps_override}, run_id={self.run_id}, copilot_session_id={self.copilot_session_id})"

    def __str__(self) -> str:
        return self.__repr__()

    def pop_totp_code(self, task_id: str) -> None:
        self.unconsumed_otp_codes.pop(task_id, None)
        if task_id in self.totp_codes:
            self.totp_codes.pop(task_id)

    def reset_attempt(self, task_id: str) -> None:
        attempt = self.multi_field_totp.get(task_id)
        if attempt is None:
            return
        attempt.valid_from = None
        attempt.valid_until = None
        attempt.filled_code_hash = None
        attempt.filled_at = None
        attempt.filled_url = None
        attempt.filled_loader_id = None
        attempt.external_code_obtained_at = None
        attempt.filled_group_identity = None
        attempt.observed_max_filled = 0
        attempt.fill_verified = False
        self.totp_codes.pop(f"{task_id}_totp_cache", None)

    def clear_multi_field_totp_rejection(self, task_id: str) -> None:
        self.multi_field_totp_rejections.pop(task_id, None)
        self.multi_field_totp_artifact_fingerprints.pop(task_id, None)
        self.multi_field_totp_mask_values.pop(task_id, None)
        self.multi_field_totp_prompt_values.pop(task_id, None)
        self.multi_field_totp_rejected_candidates.pop(task_id, None)
        self.external_otp_uses.pop(task_id, None)

    def note_external_otp_input(
        self, task_id: str, code_hash: str, expected_digits: int, budget_seconds: float
    ) -> None:
        use = self.external_otp_uses.setdefault(task_id, ExternalOTPUse(expected_digits=expected_digits))
        if use.current_code_hash != code_hash:
            use.current_code_hash = code_hash
            use.expected_digits = expected_digits
            use.deadline = time.monotonic() + budget_seconds
        use.used_code_hashes = use.used_code_hashes | {code_hash}

    def external_otp_code_used(self, task_id: str, code: str | None) -> bool:
        use = self.external_otp_uses.get(task_id)
        return (
            code is not None and use is not None and hashlib.sha256(code.encode()).hexdigest() in use.used_code_hashes
        )

    def clear_multi_field_totp_state(self, task_id: str, *, restore_unverified_external: bool = False) -> None:
        attempt = self.multi_field_totp.pop(task_id, None)
        self.seed_generated_totp_values.pop(task_id, None)
        self.unconsumed_otp_codes.pop(task_id, None)
        self.totp_codes.pop(task_id, None)
        self.totp_codes.pop(f"{task_id}_secret", None)
        cached_code = self.totp_codes.pop(f"{task_id}_totp_cache", None)
        if (
            restore_unverified_external
            and attempt is not None
            and attempt.code_source == "external"
            and attempt.filled_code_hash is not None
            and not attempt.fill_verified
            and cached_code
            and not self.external_otp_code_used(task_id, cached_code)
        ):
            self.totp_codes[task_id] = cached_code

    def register_secret_value(self, value: str | None, *, hide_from_model: bool = False) -> None:
        """Mark a value for redaction from this task's artifacts/logs (task-scoped, no workflow needed).
        When hide_from_model is True, also scrub it from the model's own view of tool output via hide_from_model()."""
        if value:
            self.runtime_secret_values.add(value)
            if hide_from_model:
                self.model_hidden_values.add(value)
                if value not in self.model_hidden_escaped:
                    self.model_hidden_escaped[value] = escaped_secret(value)

    def add_new_account_password(self, password: str) -> str:
        """Keep a password v3 made, hide it, and return the placeholder that stands for it."""
        placeholder = f"{NEW_ACCOUNT_PASSWORD_PLACEHOLDER_PREFIX}{secrets.token_hex(4)}"
        self.new_account_passwords[placeholder] = password
        self.register_new_account_passwords()
        return placeholder

    def register_new_account_passwords(self) -> None:
        """Hide every password v3 made that this run knows, also one that a parent or a child run made."""
        for password in self.new_account_passwords.values():
            self.register_secret_value(password, hide_from_model=True)

    def hide_from_model_in_any_escape(self, value: str) -> None:
        """Hide ``value`` from the model as it is and wherever a text writes it with escapes, and withhold a whole
        text whose decoding still shows it (`escaped_secrets`)."""
        self.register_secret_value(value, hide_from_model=True)
        if value:
            self.model_withheld_when_decoded.add(value)

    def _hidden_values_in(self, text: str) -> Iterator[tuple[str, str]]:
        """Each model_hidden_values entry that ``text`` shows, the one with the most letters first, and its letters: a page
        can show a value with more, fewer, or other spaces than it has."""
        unspaced = _without_spaces(text) if self.model_hidden_values else ""
        letters = {value: _without_spaces(value) for value in self.model_hidden_values}
        for value in sorted(letters, key=lambda value: len(letters[value]), reverse=True):
            if letters[value] and letters[value] in unspaced:
                yield value, letters[value]

    def hide_parts_from_model(self, lines: Sequence[Sequence[str]], *around: Sequence[str]) -> list[str]:
        """Each of ``lines``, given as the texts that it is made of, with MODEL_HIDDEN_PART_PLACEHOLDER for the characters
        that can be a part of a model_hidden_values entry: a page can show one over several texts or lines, and then
        `hide_from_model` finds it in none. What that finds stays for it. ``around`` are lists of the page's texts, each
        in an order in which they can show an entry together. Past _PART_CHECK_STEPS, all lines are withheld whole."""
        values = self.model_hidden_values
        if not values:
            return ["".join(line) for line in lines]
        own = [text for line in lines for text in line]
        page = "".join([*own, *(text for texts in around for text in texts)]).replace("\0", " ")
        steps_left = _PART_CHECK_STEPS

        def spend(steps: int) -> None:
            """Every loop counts its work here, in steps of about half a microsecond."""
            nonlocal steps_left
            steps_left -= steps
            if steps_left < 0:
                raise _TooMuchToCheck

        # Per way: how it reads a text, each value read so, and where in which value each one to three characters stand.
        ways: list[tuple[Callable[[str], str], dict[str, str], dict[str, dict[str, list[int]]]]] = []
        # Per text, its characters that show a whole value together with other texts: one or two tell nothing alone.
        together: dict[str, builtins.set[tuple[str, int]]] = defaultdict(builtins.set)
        masks = [MODEL_HIDDEN_PLACEHOLDER, MODEL_HIDDEN_PART_PLACEHOLDER, MODEL_HIDDEN_UNCHECKED_PLACEHOLDER]
        masks += [MODEL_WITHHELD_ESCAPED_TEXT, *self.new_account_passwords, *self.opaque_url_refs]
        in_full: list[str] = []

        def without_wholes(text: str) -> str:
            """``text`` with a \0 for each character that `hide_from_model` masks or has masked."""
            text = masked_before.sub(lambda found: "\0" * len(found[0]), text)
            for whole in in_full:
                pieces = _split_at(whole, text)
                spend(2 + len(text) // (100 if len(pieces) == 1 else 10))
                text = "".join("\0" * len(piece) if i % 2 else piece for i, piece in enumerate(pieces))
            return text

        def kept_for_whole(line: Sequence[str]) -> builtins.set[int]:
            return {i for i, char in enumerate(without_wholes("".join(line).replace("\0", " "))) if char == "\0"}

        @cache
        def can_show_a_part(line: tuple[str, ...]) -> bool:
            """Whether ``line`` has three characters in a row of a value."""
            said = [("".join(map(letters, line)), holders) for letters, _, holders in ways]
            return any(some[i : i + 3] in holders for some, holders in said for i in range(len(some) - 2))

        @lru_cache(maxsize=1)
        def read(
            line: tuple[str, ...], masked: frozenset[int]
        ) -> list[tuple[list[int], str, builtins.set[int], builtins.set[int]]]:
            """``line`` in each of the ways: the place of each character, the characters, with a line break for each masked
            one, which no value holds, the edges of the line's texts, and these with the edges of its words."""
            raw, starts, readings = "".join(line), [*accumulate(map(len, line), initial=0)], []
            spend(len(raw))
            for letters, *_ in ways:
                places = [i for i, char in enumerate(raw) if i in masked or letters(char)]
                edges = {bisect_left(places, start) for start in starts}
                edges |= {k + side for k, i in enumerate(places) if i in masked for side in (0, 1)}
                words = edges | {k for k in range(1, len(places)) if places[k] > places[k - 1] + 1}
                readings.append((places, "".join("\n" if i in masked else raw[i] for i in places), edges, words))
            return readings

        def parts_in(
            line: tuple[str, ...], masked: Iterable[int], among: Container[str], at_words: bool
        ) -> Iterator[tuple[str, str, str, range]]:
            """Each part of a value in ``among`` that ``line`` shows outside of ``masked`` between two edges of its texts,
            or also of its words: the value, its letters, the part's letters, and its place in the line."""
            for (places, said, edges, words), (_, spelled, holders) in zip(read(line, frozenset(masked)), ways):
                at = words if at_words else edges
                for value, start, end in _parts_shown(said, at, spelled, holders, among, spend):
                    yield value, spelled[value], said[start:end], range(places[start], places[end - 1] + 1)

        # The values that the page shows in pieces.
        shown: builtins.set[str] = builtins.set()

        def hide(line: tuple[str, ...]) -> str:
            raw = "".join(line)
            texts = [(0, raw), *zip(accumulate(map(len, line), initial=0), line)]
            showing = [(start, together[text]) for start, text in texts if text in together]
            spend(2 + len(texts) // 4 + sum(len(places) for _, places in showing))
            if not showing and not (shown and can_show_a_part(line)):
                return raw
            among = shown | {value for _, places in showing for value, _ in places}
            owned = {start + i for start, places in showing for _, i in places}
            spend(len(among) + len(raw))
            kept = kept_for_whole(line)
            masked, before = {*kept}, -1
            # What is left is read again until nothing is found in it: a line can spell a value twice.
            while before < len(masked):
                before = len(masked)
                parts = [place for *_, place in parts_in(line, masked, among, at_words=True)]
                spend(sum(map(len, parts)) // 10)
                masked.update(owned, *parts)
                shown.update(value for value, *_ in parts_in(line, masked, values, at_words=False))
                among |= shown
            return "".join(
                MODEL_HIDDEN_PART_PLACEHOLDER if is_part else "".join(raw[i] for i in some)
                for is_part, some in groupby(range(len(raw)), lambda i: i in masked and i not in kept)
            )

        try:
            for left_out in _LEFT_OUT:
                spelled = {value: left_out.sub("", value) for value in values}
                holders: dict[str, dict[str, list[int]]] = defaultdict(dict)
                for value, whole in spelled.items():
                    spend(1 + 5 * len(whole))
                    for i, n in product(range(len(whole)), (1, 2, 3)) if len(whole) > 2 else ():
                        if i + n <= len(whole):
                            holders[whole[i : i + n]].setdefault(value, []).append(i)
                ways.append((cache(partial(left_out.sub, "")), spelled, holders))
            spend(len(page) + (len(values) + len(masks)) * len(page) // 300)
            masked_before = re.compile("|".join(re.escape(mask) for mask in masks if mask in page) or "(?!)")
            in_full += (whole for _, whole in self._hidden_values_in(page))
            for texts in (own, *around):
                for letters, spelled, holders in ways:
                    said = "".join(map(letters, texts))
                    seen = [value for value, whole in spelled.items() if len(whole) > 2 and whole in said]
                    spend(len(said) * (100 + len(seen)) // 500 if seen else 0)
                    places = (
                        [(text, i) for text in texts for i, char in enumerate(text) if letters(char)] if seen else []
                    )
                    for value in seen:
                        for found in re.finditer(re.escape(spelled[value]), said):
                            spend(len(found[0]))
                            for text, i in places[found.start() : found.end()]:
                                together[text].add((value, i))
                # A line can show one word in two elements, and a word holds no sign, so the values are read without any.
                whole_texts = map("".join, lines) if texts is own else texts
                words = [(text, word) for text in whole_texts for word in _WORD.finditer(text)]
                for value, k in _words_that_spell((word[0] for _, word in words), *ways[-1][1:], spend):
                    text, word = words[k]
                    spend(len(word[0]))
                    together[text].update((value, i) for i in range(*word.span()))
            # Words of several lines can tell a value together, each beside other words.
            told: dict[tuple[str, str], builtins.set[str]] = defaultdict(builtins.set)
            mine = {*map(tuple, lines)}
            different = {*mine, *((text,) for texts in around for text in texts)}
            spend(4 * len(different))
            for line in different:
                if can_show_a_part(line):
                    kept = kept_for_whole(line)
                    for value, whole, part, _ in parts_in(line, kept, values, at_words=True):
                        told[value, whole].add(part)
                    if line in mine:
                        shown.update(value for value, *_ in parts_in(line, kept, values, at_words=False))
            for (value, whole), parts in told.items():
                left = bytearray(len(whole))
                for part in parts:
                    at = whole.find(part)
                    while at >= 0:
                        spend(1 + len(whole) * len(part) // 1000)
                        left[at : at + len(part)] = b"\1" * len(part)
                        at = whole.find(part, at + 1)
                if b"\0\0\0" not in left:
                    shown.add(value)
            hidden, before = [], -1
            while before < len(shown):
                before, hidden = len(shown), [hide(tuple(line)) for line in lines]

            def bare(line: Sequence[str], gap: str) -> str:
                return "\n" + without_wholes("".join(line).replace("\0", gap)).replace("\0", " ")

            # With a hole in it, `hide_from_model` would not find a signed address or an escaped value, and show the rest.
            # It reads all these lines at once, as nothing that it looks for goes over a \0.
            cut = [k for k, raw in enumerate(map("".join, lines)) if hidden[k] != raw]
            if not cut:
                return hidden
            for text in {"\0".join(bare(lines[k], gap) for k in cut) for gap in ("", " ")}:
                self._count_search(text, spend)
                masked = self.hide_from_model(text, spend)
                for k, before_it, after_it in zip_longest(cut, text.split("\0"), masked.split("\0")):
                    if after_it != before_it:
                        hidden[k] = MODEL_HIDDEN_PART_PLACEHOLDER
            return hidden
        except _TooMuchToCheck:
            LOG.info("Withheld all lines: too much text to check for parts of a hidden value", lines=len(lines))
            return [MODEL_HIDDEN_UNCHECKED_PLACEHOLDER] * len(lines)

    def _count_search(self, text: str, spend: Callable[[int], None]) -> None:
        """Tells ``spend`` at most how many steps of `hide_parts_from_model` it takes `hide_from_model` to search ``text``
        for the values, also for escaped ones: a site can write the beginning of one in it again and again."""
        values = self.model_hidden_values
        spend(len(text) + len(values) * (5 + len(text) // 5) + sum(map(len, values)) // 500)
        if not any(marker in text for marker in ESCAPE_MARKERS):
            return
        decoded = []
        for stage in decoding_stages(text) if self.model_withheld_when_decoded else ():
            spend(len(stage))
            decoded.append(stage)
        for value, secret in self.model_hidden_escaped.items():
            for read in (text, *decoded) if value in self.model_withheld_when_decoded else (text,):
                # The search goes further than one character only where the value's first one or an escape stands, and
                # further than BEGINNING_LENGTH only where these stand.
                starts = read.count(value[0]) + sum(map(read.count, ESCAPE_MARKERS))
                spend(len(read) // 50 + starts * (1 + min(len(value), BEGINNING_LENGTH) // 3))
                at = 0
                while found := secret.beginning.search(read, at):
                    spend(1 + len(value) // 3)
                    at = found.start() + 1

    def hide_from_model(self, text: str, spend: Callable[[int], None] = _uncounted) -> str:
        """Return ``text`` with everything that must not reach the model's view of tool output replaced
        by a model-safe surrogate: first each model_hidden_values entry by MODEL_HIDDEN_PLACEHOLDER, or by its own
        placeholder if v3 made it as a password (longest value first so a substring value can't fragment a longer
        one), whatever spaces and line breaks the text has in it, then each known payload signed-URL by its opaque
        token (by PROVENANCE, not shape), then each escaped form of a model_hidden_values entry. ``spend`` is told the
        steps that the addresses take. Same object when nothing matches."""
        shown = {password: placeholder for placeholder, password in self.new_account_passwords.items()}
        for value, whole in self._hidden_values_in(text):
            text = shown.get(value, MODEL_HIDDEN_PLACEHOLDER).join(_split_at(whole, text)[::2])
        text = mask_opaque_urls_in_text(text, self.opaque_url_refs, spend=spend)
        if self.model_hidden_escaped and any(marker in text for marker in ESCAPE_MARKERS):
            for value in sorted(self.model_hidden_escaped, key=len, reverse=True):
                secret = self.model_hidden_escaped[value]
                if secret.pattern.search(text):
                    text = secret.pattern.sub(shown.get(value, MODEL_HIDDEN_PLACEHOLDER), text)
            withheld = [self.model_hidden_escaped[value] for value in self.model_withheld_when_decoded]
            if withheld and shows_escaped_secret(text, withheld):
                LOG.info("Withheld a text whose decoding still shows a hidden value", withheld_chars=len(text))
                return MODEL_WITHHELD_ESCAPED_TEXT
        return text

    def record_dialog_message(self, dialog_type: str, dialog_message: str) -> None:
        """Buffer a dialog with FIFO cap; identical entries bump a count instead of duplicating."""
        if not dialog_message:
            return
        if len(dialog_message) > MAX_DIALOG_MESSAGE_CHARS:
            dialog_message = dialog_message[:MAX_DIALOG_MESSAGE_CHARS] + "…"
        for entry in self.recent_dialog_messages:
            if entry["type"] == dialog_type and entry["message"] == dialog_message:
                entry["count"] += 1
                return
        self.recent_dialog_messages.append({"type": dialog_type, "message": dialog_message, "count": 1})
        if len(self.recent_dialog_messages) > MAX_RECENT_DIALOG_MESSAGES:
            del self.recent_dialog_messages[0]

    def format_recent_dialog_messages(self) -> str | None:
        """Render the buffered dialogs into prompt-ready text without clearing; None when empty."""
        if not self.recent_dialog_messages:
            return None
        lines: list[str] = []
        for entry in self.recent_dialog_messages:
            suffix = f" (x{entry['count']})" if entry["count"] > 1 else ""
            lines.append(f"[{entry['type']}{suffix}] {entry['message']}")
        return "\n".join(lines)

    def clear_recent_dialog_messages(self) -> None:
        """Drop the buffered dialogs once the prompt has consumed them."""
        self.recent_dialog_messages.clear()

    def add_magic_link_page(self, task_id: str, page: Page) -> None:
        self.magic_link_pages[task_id] = page

    def has_magic_link_page(self, task_id: str) -> bool:
        if task_id not in self.magic_link_pages:
            return False

        page = self.magic_link_pages[task_id]
        if page.is_closed():
            self.magic_link_pages.pop(task_id)
            return False
        return True

    def record_download_popup_claim(
        self,
        task_id: str,
        page: Page,
        baseline_files: Iterable[str] | None = None,
        session_observed: bool = False,
        session_baseline_files: Iterable[str] | None = None,
    ) -> None:
        claims = self.download_popup_claims.setdefault(task_id, [])
        if all(existing is not page for existing in claims):
            claims.append(page)
        self._anchor_download_popup_claim_baseline(task_id, page, baseline_files)
        self._augment_download_popup_claim_session_baseline(task_id, page, session_baseline_files)
        if session_observed:
            self.download_popup_claim_session_observed.setdefault(task_id, builtins.set()).add(id(page))

    def anchor_download_popup_recovery_grace(self, task_id: str, page: Page, now: float) -> None:
        # First-wins: anchor the recovery-observation grace to the FIRST eligible blank-page recovery
        # observation of this exact Page. A later recovery call (or re-entry/cancellation) reuses this
        # anchor and consumes the remaining budget rather than restarting it; siblings are independent.
        self.download_popup_recovery_grace_started_at.setdefault(task_id, {}).setdefault(id(page), now)

    def _anchor_download_popup_claim_baseline(
        self, task_id: str, page: Page, baseline_files: Iterable[str] | None
    ) -> None:
        # setdefault -> anchor to the FIRST creation snapshot, mirroring the creation anchor above. A
        # None snapshot (a caller without a resolved download dir) records nothing, so recovery falls
        # back to the block baseline for that page rather than a wrong page-specific one.
        if baseline_files is None:
            return
        self.download_popup_claim_baseline.setdefault(task_id, {}).setdefault(id(page), tuple(baseline_files))

    def _augment_download_popup_claim_session_baseline(
        self, task_id: str, page: Page, session_baseline_files: Iterable[str] | None
    ) -> None:
        # UNION (not setdefault): a later session observation for a re-recorded page can only make the
        # baseline more conservative, so augment it rather than keep the stale first snapshot.
        if session_baseline_files is None:
            return
        self.download_popup_claim_session_baseline.setdefault(task_id, {}).setdefault(id(page), builtins.set()).update(
            session_baseline_files
        )

    def download_popup_claim_baseline_for(self, task_id: str, page: Page) -> tuple[str, ...] | None:
        """The exact-Page download baseline captured when this page's claim was created, or None when
        no snapshot was anchored for it."""
        by_page = self.download_popup_claim_baseline.get(task_id)
        if not by_page:
            return None
        return by_page.get(id(page))

    def download_popup_claim_session_baseline_for(self, task_id: str, page: Page) -> tuple[str, ...] | None:
        """The augmented per-Page session baseline (every session observation unioned across re-records),
        or None when none was anchored for it."""
        by_page = self.download_popup_claim_session_baseline.get(task_id)
        if not by_page:
            return None
        session = by_page.get(id(page))
        return tuple(session) if session is not None else None

    def download_popup_claim_session_was_observed(self, task_id: str, page: Page) -> bool:
        """Whether this exact page's claim baseline was built with a browser-session listing. False for a
        v4 false-click claim (local-only baseline), so recovery must not union session files for it."""
        return id(page) in self.download_popup_claim_session_observed.get(task_id, builtins.set())

    def mark_download_popup_claim_delta_siblings(self, task_id: str, pages: Iterable[Page]) -> None:
        """Mark exact popup Pages claimed together in one multi-popup delta sweep as sibling-ambiguous, so
        recovery cannot causally attribute a new file to one of them over the others."""
        bucket = self.download_popup_claim_delta_siblings.setdefault(task_id, builtins.set())
        for page in pages:
            bucket.add(id(page))

    def download_popup_claim_has_delta_siblings(self, task_id: str, page: Page) -> bool:
        """Whether this exact page was claimed alongside siblings in one multi-popup delta sweep."""
        return id(page) in self.download_popup_claim_delta_siblings.get(task_id, builtins.set())

    def remaining_download_popup_grace(self, task_id: str, page: Page, grace: float, now: float) -> float | None:
        """Remaining grace for ONE exact page: ``grace - (now - started)`` clamped at 0.0 (an aged
        anchor never waits again). None when this exact page has no recovery-grace anchor yet."""
        by_page = self.download_popup_recovery_grace_started_at.get(task_id)
        if not by_page:
            return None
        started = by_page.get(id(page))
        if started is None:
            return None
        return max(0.0, grace - (now - started))

    def _drop_claim_deadline_if_unreferenced(self, task_id: str, page: Page) -> None:
        # The recovery-grace anchor and the baseline snapshot are strict subordinates of the union of the
        # two Page registries: drop them only once the exact page is gone from BOTH, so a page still live
        # in the sibling registry keeps them.
        if self.has_download_popup_claim(task_id, page):
            return
        by_page = self.download_popup_recovery_grace_started_at.get(task_id)
        if by_page:
            by_page.pop(id(page), None)
            if not by_page:
                del self.download_popup_recovery_grace_started_at[task_id]
        baseline_by_page = self.download_popup_claim_baseline.get(task_id)
        if baseline_by_page:
            baseline_by_page.pop(id(page), None)
            if not baseline_by_page:
                del self.download_popup_claim_baseline[task_id]
        session_observed = self.download_popup_claim_session_observed.get(task_id)
        if session_observed:
            session_observed.discard(id(page))
            if not session_observed:
                del self.download_popup_claim_session_observed[task_id]
        session_baseline_by_page = self.download_popup_claim_session_baseline.get(task_id)
        if session_baseline_by_page:
            session_baseline_by_page.pop(id(page), None)
            if not session_baseline_by_page:
                del self.download_popup_claim_session_baseline[task_id]
        delta_siblings = self.download_popup_claim_delta_siblings.get(task_id)
        if delta_siblings:
            delta_siblings.discard(id(page))
            if not delta_siblings:
                del self.download_popup_claim_delta_siblings[task_id]

    def discard_download_popup_claim(self, task_id: str, page: Page) -> bool:
        """Retire a stale claim once its exact Page is reused as a later action's initiating page.
        Removes only entries where ``existing is page``, preserves sibling claims and other task
        buckets, deletes the task key when its bucket becomes empty, and returns whether a claim was
        removed."""
        claims = self.download_popup_claims.get(task_id)
        if not claims:
            return False
        remaining = [existing for existing in claims if existing is not page]
        if len(remaining) == len(claims):
            return False
        if remaining:
            self.download_popup_claims[task_id] = remaining
        else:
            del self.download_popup_claims[task_id]
        self._drop_claim_deadline_if_unreferenced(task_id, page)
        return True

    def has_download_popup_claim(self, task_id: str, page: Page) -> bool:
        return any(existing is page for existing in self.download_popup_claims.get(task_id, [])) or any(
            existing is page for existing in self.download_popup_late_candidates.get(task_id, [])
        )

    def arm_download_popup_context_listener(
        self, task_id: str, browser_context: Any, callback: Callable[[Any], None]
    ) -> None:
        listeners = self.download_popup_context_listeners.setdefault(task_id, [])
        if any(existing_context is browser_context for existing_context, _ in listeners):
            return

        def capture_if_current(page: Any) -> None:
            # A queued callback or failed remove_listener must not resurrect an expired reservation.
            if any(
                current_callback is capture_if_current
                for _, current_callback in self.download_popup_context_listeners.get(task_id, [])
            ):
                callback(page)

        browser_context.on("page", capture_if_current)
        listeners.append((browser_context, capture_if_current))

    def stop_download_popup_capture(self, task_id: str) -> None:
        for browser_context, callback in self.download_popup_context_listeners.pop(task_id, []):
            try:
                browser_context.remove_listener("page", callback)
            except Exception:
                pass

    def record_download_popup_late_candidate(
        self,
        task_id: str,
        page: Page,
        baseline_files: Iterable[str] | None = None,
        session_observed: bool = False,
        session_baseline_files: Iterable[str] | None = None,
    ) -> None:
        candidates = self.download_popup_late_candidates.setdefault(task_id, [])
        if all(existing is not page for existing in candidates):
            candidates.append(page)
        self._anchor_download_popup_claim_baseline(task_id, page, baseline_files)
        self._augment_download_popup_claim_session_baseline(task_id, page, session_baseline_files)
        if session_observed:
            self.download_popup_claim_session_observed.setdefault(task_id, builtins.set()).add(id(page))

    def discard_download_popup_late_candidate(self, task_id: str, page: Page) -> bool:
        """Retire a late candidate once its exact Page is a deliberately-created/adopted tab. Mirrors
        ``discard_download_popup_claim``: removes only ``existing is page``, preserves siblings, drops the
        task key when empty, and returns whether a candidate was removed."""
        candidates = self.download_popup_late_candidates.get(task_id)
        if not candidates:
            return False
        remaining = [existing for existing in candidates if existing is not page]
        if len(remaining) == len(candidates):
            return False
        if remaining:
            self.download_popup_late_candidates[task_id] = remaining
        else:
            del self.download_popup_late_candidates[task_id]
        self._drop_claim_deadline_if_unreferenced(task_id, page)
        return True

    def release_download_popup_claim(self, task_id: str, page: Page) -> None:
        """Release ONE exact Page from both download-popup reservation registries (claim + late-candidate)
        by identity, dropping its subordinate creation anchor and baseline snapshot. Preserves sibling,
        task, and context entries and is idempotent. This is the narrow release primitive; call it to
        release an expired dead-blank recovery claim."""
        self.discard_download_popup_claim(task_id, page)
        self.discard_download_popup_late_candidate(task_id, page)

    def retire_intentional_page(self, task_id: str, page: Page) -> None:
        """Retire a deliberately-created/adopted Page (NEW_TAB, magic link) from BOTH download-popup
        reservation registries by exact identity. A newly created page joins the context and is recorded by
        the ``context.on("page")`` owner while still blank; an intentional page must never be closed by a
        delayed download credit. Same exact-Page release as ``release_download_popup_claim`` -- named for
        the deliberate-tab-protection intent at NEW_TAB/magic-link sites."""
        self.release_download_popup_claim(task_id, page)

    def detach_all_download_popup_context_listeners(self) -> None:
        for task_id in list(self.download_popup_context_listeners):
            self.stop_download_popup_capture(task_id)
        self.download_popup_claims.clear()
        self.download_popup_late_candidates.clear()
        self.pending_download_reservation_release.clear()
        self.download_popup_recovery_grace_started_at.clear()
        self.download_popup_claim_baseline.clear()
        self.download_popup_claim_session_observed.clear()
        self.download_popup_claim_session_baseline.clear()
        self.download_popup_claim_delta_siblings.clear()

    def take_download_popup_late_candidates(self, task_id: str) -> list[Page]:
        self.stop_download_popup_capture(task_id)
        taken = self.download_popup_late_candidates.pop(task_id, [])
        for page in taken:
            self._drop_claim_deadline_if_unreferenced(task_id, page)
        return taken

    def take_download_popup_claims(self, task_id: str) -> list[Page]:
        self.stop_download_popup_capture(task_id)
        taken = self.download_popup_claims.pop(task_id, [])
        for page in taken:
            self._drop_claim_deadline_if_unreferenced(task_id, page)
        return taken

    def clear_download_popup_claims(self, task_id: str) -> None:
        self.stop_download_popup_capture(task_id)
        self.download_popup_claims.pop(task_id, None)
        self.download_popup_late_candidates.pop(task_id, None)
        self.pending_download_reservation_release.pop(task_id, None)
        self.download_popup_recovery_grace_started_at.pop(task_id, None)
        self.download_popup_claim_baseline.pop(task_id, None)
        self.download_popup_claim_session_observed.pop(task_id, None)
        self.download_popup_claim_session_baseline.pop(task_id, None)
        self.download_popup_claim_delta_siblings.pop(task_id, None)

    def snapshot_download_popup_reservations(self, task_id: str) -> tuple[tuple[Page, ...], tuple[Page, ...]]:
        return (
            tuple(self.download_popup_claims.get(task_id, [])),
            tuple(self.download_popup_late_candidates.get(task_id, [])),
        )

    def retain_download_popup_reservations(
        self, task_id: str, snapshot: tuple[tuple[Page, ...], tuple[Page, ...]]
    ) -> None:
        self.stop_download_popup_capture(task_id)
        # Filter current entries so adoption and credit consumption are never undone.
        for registry, prior_pages in (
            (self.download_popup_claims, snapshot[0]),
            (self.download_popup_late_candidates, snapshot[1]),
        ):
            remaining = [
                page for page in registry.get(task_id, []) if any(page is prior_page for prior_page in prior_pages)
            ]
            if remaining:
                registry[task_id] = remaining
            else:
                registry.pop(task_id, None)
        self._prune_claim_deadlines(task_id)

    def _prune_claim_deadlines(self, task_id: str) -> None:
        # The recovery-grace anchor and the baseline snapshot are strict subordinates of the two Page
        # registries: prune BOTH against the same live-id set, or a stale baseline (first-wins under
        # id() reuse) could later attach to a freshly created Page in the miscredit direction.
        live_ids = {id(p) for p in self.download_popup_claims.get(task_id, [])}
        live_ids |= {id(p) for p in self.download_popup_late_candidates.get(task_id, [])}
        for registry in (self.download_popup_recovery_grace_started_at, self.download_popup_claim_baseline):
            by_page = registry.get(task_id)
            if not by_page:
                continue
            for page_id in [pid for pid in by_page if pid not in live_ids]:
                by_page.pop(page_id, None)
            if not by_page:
                del registry[task_id]
        session_observed = self.download_popup_claim_session_observed.get(task_id)
        if session_observed:
            session_observed.intersection_update(live_ids)
            if not session_observed:
                del self.download_popup_claim_session_observed[task_id]
        session_baseline_by_page = self.download_popup_claim_session_baseline.get(task_id)
        if session_baseline_by_page:
            for page_id in [pid for pid in session_baseline_by_page if pid not in live_ids]:
                session_baseline_by_page.pop(page_id, None)
            if not session_baseline_by_page:
                del self.download_popup_claim_session_baseline[task_id]
        delta_siblings = self.download_popup_claim_delta_siblings.get(task_id)
        if delta_siblings:
            delta_siblings.intersection_update(live_ids)
            if not delta_siblings:
                del self.download_popup_claim_delta_siblings[task_id]

    def stash_pending_download_reservation_release(
        self, task_id: str, snapshot: tuple[tuple[Page, ...], tuple[Page, ...]]
    ) -> None:
        """Keep the earliest failed dispatch's snapshot for release at the step's no-credit seam.
        A later dispatched success cancels this instruction, retaining all live reservations for credit or cleanup.
        """
        self.pending_download_reservation_release.setdefault(task_id, snapshot)

    def cancel_pending_download_reservation_release(self, task_id: str) -> None:
        self.pending_download_reservation_release.pop(task_id, None)

    def apply_pending_download_reservation_release(self, task_id: str) -> None:
        """Release a previously-deferred dispatched-then-failed epoch if the credit seam did not consume
        it. A no-op when nothing is pending; when credit already emptied the registries, the retain
        filters to an empty set and is inert."""
        snapshot = self.pending_download_reservation_release.pop(task_id, None)
        if snapshot is None:
            return
        self.retain_download_popup_reservations(task_id, snapshot)

    def mark_cleanup_downloads_recorded(self, task_id: str) -> None:
        self.cleanup_downloads_recorded_task_ids.add(task_id)

    def cleanup_downloads_recorded(self, task_id: str) -> bool:
        return task_id in self.cleanup_downloads_recorded_task_ids

    async def record_configured_download(self, path: str, workflow_run_id: str) -> None:
        # The file, owner and identity are fixed before the first await; the worker only reads, and only this task
        # publishes, so a cancelled, replaced or re-owned recording grants nothing.
        resolved = os.path.realpath(path)
        self.configured_downloads.pop(resolved, None)
        organization_id = self.organization_id
        try:
            identity = _file_identity(resolved)
        except OSError:
            return
        stop = threading.Event()
        worker = asyncio.ensure_future(asyncio.to_thread(_receipt_digest, resolved, identity, stop))
        try:
            digest = await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait({worker})
            raise
        try:
            unchanged = _file_identity(resolved) == identity
        except OSError:
            unchanged = False
        if digest is not None and unchanged and self.organization_id == organization_id:
            self.configured_downloads[resolved] = (organization_id, workflow_run_id, identity, digest)

    def configured_download_digest(self, path: str, organization_id: str, workflow_run_id: str | None) -> str | None:
        resolved = os.path.realpath(path)
        recorded = self.configured_downloads.get(resolved)
        if recorded is None or recorded[:2] != (organization_id, workflow_run_id):
            return None
        try:
            unchanged = _file_identity(resolved) == recorded[2]
        except OSError:
            unchanged = False
        if not unchanged:
            # Consumed: restored bytes or an equal replacement were never named by Skyvern.
            self.configured_downloads.pop(resolved, None)
            return None
        return recorded[3]

    def record_download_failure(self, task_id: str, reason: str, failure_key: str | None = None) -> None:
        if failure_key is not None:
            self.download_failure_reasons_by_key.setdefault(task_id, {}).setdefault(failure_key, []).append(reason)
            return
        reasons = self.download_failure_reasons.setdefault(task_id, [])
        if reason not in reasons:
            reasons.append(reason)

    def resolve_download_failure(self, task_id: str, failure_key: str) -> None:
        reasons = self.download_failure_reasons_by_key.get(task_id)
        if reasons is not None:
            outstanding = reasons.get(failure_key)
            if outstanding:
                outstanding.pop()
                if not outstanding:
                    reasons.pop(failure_key, None)
            if not reasons:
                self.download_failure_reasons_by_key.pop(task_id, None)

    def consume_download_failures(self, task_id: str) -> list[str]:
        reasons = self.download_failure_reasons.pop(task_id, [])
        keyed_reasons = self.download_failure_reasons_by_key.pop(task_id, {})
        return list(dict.fromkeys([*reasons, *(reason for values in keyed_reasons.values() for reason in values)]))

    def flush_feature_flags(self) -> None:
        if not self.feature_flag_entries:
            return

        has_workflow = bool(self.workflow_run_id)
        has_task = bool(self.task_id or self.task_v2_id or self.run_id)

        if not (has_workflow or has_task):
            LOG.debug(
                "Discarding feature flag entries for non-run context",
                count=len(self.feature_flag_entries),
            )
            self.feature_flag_entries.clear()
            return

        feature_resolutions = dict(sorted(self.feature_flag_entries.items()))
        log_fields: dict[str, Any] = {
            "organization_id": str(self.organization_id or ""),
            "feature_resolutions": feature_resolutions,
            "service_name": settings.OTEL_SERVICE_NAME,
        }
        if self.workflow_run_id:
            log_fields["workflow_run_id"] = str(self.workflow_run_id)
        if self.workflow_permanent_id:
            log_fields["workflow_permanent_id"] = str(self.workflow_permanent_id)
        if self.task_id:
            log_fields["task_id"] = str(self.task_id)
        if self.task_v2_id:
            log_fields["task_v2_id"] = str(self.task_v2_id)
        if self.run_id:
            log_fields["run_id"] = str(self.run_id)
        if self.browser_session_id:
            log_fields["browser_session_id"] = str(self.browser_session_id)
        if self.request_id:
            log_fields["request_id"] = str(self.request_id)

        event_name = "workflow_feature_flags" if has_workflow else "task_feature_flags"
        LOG.info(event_name, **log_fields)
        self.feature_flag_entries.clear()


_context: ContextVar[SkyvernContext | None] = ContextVar(
    "Global context",
    default=None,
)

_WORKFLOW_LOG_ATTEMPT: ContextVar[tuple[str, int] | None] = ContextVar("workflow_log_attempt", default=None)


@contextmanager
def workflow_log_attempt(workflow_run_id: str, attempt_number: int) -> Iterator[None]:
    # Child flush tasks retain this identity even after the workflow context is replaced or removed.
    token = _WORKFLOW_LOG_ATTEMPT.set((workflow_run_id, attempt_number))
    try:
        yield
    finally:
        _WORKFLOW_LOG_ATTEMPT.reset(token)


def current_workflow_log_attempt(workflow_run_id: str) -> int | None:
    origin = _WORKFLOW_LOG_ATTEMPT.get()
    return origin[1] if origin is not None and origin[0] == workflow_run_id else None


def current() -> SkyvernContext | None:
    """
    Get the current context

    Returns:
        The current context, or None if there is none
    """
    return _context.get()


def new_account_passwords() -> dict[str, str]:
    context = current()
    return context.new_account_passwords if context is not None else {}


def sign_up_passwords() -> builtins.set[str]:
    context = current()
    return context.sign_up_passwords if context is not None else builtins.set()


def holds_new_account_password(text: str | None) -> bool:
    if not isinstance(text, str):
        return False
    return any(placeholder in text or password in text for placeholder, password in new_account_passwords().items())


def redact_new_account_passwords(value: Any) -> Any:
    """``value`` with each password v3 made in this run as its placeholder, for what a model reads or a prompt saves."""
    return _replaced_in_strings(value, {password: name for name, password in new_account_passwords().items()})


def show_new_account_passwords(value: Any) -> Any:
    """``value`` with each placeholder as its password, for a page or for the customer's own data."""
    return _replaced_in_strings(value, new_account_passwords())


def redact_new_account_passwords_as_note(value: Any) -> Any:
    """``value`` with each password and each placeholder as a note, for the run's saved steps and its reason."""
    made = new_account_passwords()
    return _replaced_in_strings(value, dict.fromkeys([*made, *made.values()], NEW_ACCOUNT_PASSWORD_NOTE))


def _generated_password_message(password: str) -> bytes:
    return _GENERATED_PASSWORD_DOMAIN + b"\x00" + password.encode("utf-8", "surrogatepass")


def new_account_password_record(passwords: Iterable[str]) -> dict[str, str]:
    return {
        keyed_digest(SigningScope.shared, _generated_password_message(password)): password for password in passwords
    }


def recorded_new_account_passwords(outputs: Any) -> frozenset[str]:
    """The passwords that saved block ``outputs`` record. An entry counts only if the server's key signed it, so a
    customer's own fields, for example in the answer of a text prompt, never do."""
    if isinstance(outputs, (list, tuple)):
        return frozenset().union(*map(recorded_new_account_passwords, outputs))
    if not isinstance(outputs, Mapping):
        return frozenset()
    record = outputs.get(GENERATED_PASSWORDS_KEY)
    entries = record.items() if isinstance(record, Mapping) else ()
    made = [
        text
        for sign, text in entries
        if isinstance(text, str) and sign in stored_digests(SigningScope.shared, _generated_password_message(text))
    ]
    return frozenset(made).union(*map(recorded_new_account_passwords, outputs.values()))


def note_recorded_new_account_passwords(value: Any, outputs: Any) -> Any:
    """``value`` with a note for each password that the saved ``outputs`` record."""
    return _replaced_in_strings(
        value, dict.fromkeys(recorded_new_account_passwords(outputs), NEW_ACCOUNT_PASSWORD_NOTE)
    )


def ensure_context() -> SkyvernContext:
    """
    Get the current context, or raise an error if there is none

    Returns:
        The current context if there is one

    Raises:
        RuntimeError: If there is no current context
    """
    context = current()
    if context is None:
        raise RuntimeError("No skyvern context")
    return context


def record_browser_timeout(operation: BrowserOperation, *, frame_kind: FrameKind | None = None) -> None:
    """Note that a browser-protocol operation went unanswered. Outside a run there is nothing to
    tally against, and callers are hot paths, so a missing context is silently a no-op."""
    context = current()
    if context is not None:
        context.browser_health.record_timeout(operation, frame_kind=frame_kind)


def record_browser_success() -> None:
    context = current()
    if context is not None:
        context.browser_health.record_success()


def record_browser_recovery(operation: BrowserOperation) -> None:
    context = current()
    if context is not None:
        context.browser_health.record_recovery(operation)


def set(context: SkyvernContext) -> None:
    """
    Set the current context

    Args:
        context: The context to set

    Returns:
        None
    """
    _context.set(context)


def replace(context: SkyvernContext) -> None:
    """
    Flush the current context summary, then replace it with a new context.

    Args:
        context: The context to set

    Returns:
        None
    """
    _cleanup_outgoing_context(current())
    _context.set(context)


def _cleanup_outgoing_context(context: SkyvernContext | None) -> None:
    if context is None:
        return
    if context.feature_flag_entries:
        context.flush_feature_flags()
    context.cleanup_pending_file_chooser()
    # The download-popup context.on("page") listeners are owned for the lifetime of THIS context. Detaching
    # them here (reset/replace/_restore) guarantees a task that abandons before clean_up_task cannot leak a
    # listener on a persistent BrowserContext. scoped() cleans a distinct child context whose buckets are
    # empty, so this stays a no-op for the still-current task's own listeners.
    context.detach_all_download_popup_context_listeners()


def _restore(token: Token[SkyvernContext | None]) -> None:
    """
    Flush the current context summary and restore the previous context using a token.

    Args:
        token: ContextVar token returned by ContextVar.set()

    Returns:
        None
    """
    _cleanup_outgoing_context(current())
    _context.reset(token)


@contextmanager
def scoped(
    context: SkyvernContext,
    *,
    propagate_captcha_timeout: bool = False,
) -> Iterator[SkyvernContext]:
    """
    Temporarily scope the current context to a fresh child context.

    Args:
        context: The child context to set for the scope
        propagate_captcha_timeout: When True, copy the child's
            ``consecutive_captcha_timeouts`` back to the parent on exit.
            Only enable for scopes that represent real task executions
            (e.g. run_task_v2), not placeholder contexts.

    Yields:
        The child context
    """
    parent = _context.get() if propagate_captcha_timeout else None
    token = _context.set(context)
    try:
        yield context
    finally:
        if parent is not None:
            parent.consecutive_captcha_timeouts = context.consecutive_captcha_timeouts
        _restore(token)


def reset() -> None:
    """
    Reset the current context

    Returns:
        None
    """
    _cleanup_outgoing_context(current())
    _context.set(None)
