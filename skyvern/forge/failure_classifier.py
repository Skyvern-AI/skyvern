from __future__ import annotations

import hashlib
import json
import math
import re
from enum import StrEnum
from typing import Any

import structlog

from skyvern.constants import PROXY_TRANSPORT_NAV_ERRORS
from skyvern.exceptions import (
    MAILBOX_NEEDS_RECONNECT_REASONS,
    NO_ADDRESS_RECORD_NAV_ERROR_MARKER,
    UNREACHABLE_HOST_NAV_ERROR_MARKER,
    CaptchaSolveError,
    FailedToNavigateToUrl,
    MailboxProvider,
    UnreachableNavigationHost,
)
from skyvern.forge.sdk.schemas.har_evidence import (
    FINAL_HAR_USER_MATCH_REASON_CODE,
    is_final_har_user_match_entry,
    without_final_har_user_match,
)
from skyvern.schemas.workflows import CodeBlockFailureKind

LOG = structlog.get_logger(__name__)


class FailureCategory(StrEnum):
    ANTI_BOT_DETECTION = "ANTI_BOT_DETECTION"
    PROXY_ERROR = "PROXY_ERROR"
    BROWSER_ERROR = "BROWSER_ERROR"
    BROWSER_SESSION_EXPIRED = "BROWSER_SESSION_EXPIRED"
    NAVIGATION_FAILURE = "NAVIGATION_FAILURE"
    PAGE_LOAD_TIMEOUT = "PAGE_LOAD_TIMEOUT"
    ELEMENT_STATE_TIMEOUT = "ELEMENT_STATE_TIMEOUT"
    AUTH_FAILURE = "AUTH_FAILURE"
    LLM_ERROR = "LLM_ERROR"
    CREDENTIAL_ERROR = "CREDENTIAL_ERROR"
    DATA_EXTRACTION_FAILURE = "DATA_EXTRACTION_FAILURE"
    ELEMENT_NOT_FOUND = "ELEMENT_NOT_FOUND"
    WRONG_PAGE_STATE = "WRONG_PAGE_STATE"
    MAX_STEPS_EXCEEDED = "MAX_STEPS_EXCEEDED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    LLM_REASONING_ERROR = "LLM_REASONING_ERROR"
    INFRASTRUCTURE_ERROR = "INFRASTRUCTURE_ERROR"
    WEBSITE_ERROR = "WEBSITE_ERROR"
    PARAMETER_BINDING_ERROR = "PARAMETER_BINDING_ERROR"
    UNKNOWN = "UNKNOWN"


# Matches the activity/heartbeat timeout tokens the worker persists when a Temporal-activity
# timeout finalizes a run. Word-anchored so "inactivity timeout" (a distinct page-level reason)
# is NOT caught and correctly stays PAGE_LOAD_TIMEOUT.
_INFRA_TIMEOUT_RE = re.compile(r"\b(?:activity|heartbeat) timeout\b")
# Playwright names the operation that timed out. A locator operation waiting for an element to
# reach a state is not a page-load failure, and telling the user to confirm the URL for one sends
# both them and copilot repair after the wrong thing. Truncated messages keep only the call-log
# tail ("waiting for locator(...)"), so the bare forms match too.
_ELEMENT_OPERATION_RE = re.compile(
    r"\b(?:locator\.[a-z_]+\b|locator\(|wait_for_selector\b|waiting for selector\b|get_by_[a-z_]+)"
)
# Selector payloads name page structure, not failure semantics: `locator('#password')` is the
# element waited for, not a rejected login. Auth keyword scans run on text with these excised.
_SELECTOR_PAYLOAD_RE = re.compile(r"(?:locator|get_by_[a-z_]+|wait_for_selector)\([^)]*\)|selector ['\"][^'\"]*['\"]")

_PROXY_TRANSPORT_CODES_LOWER = tuple(code.lower() for code in PROXY_TRANSPORT_NAV_ERRORS)
_NO_ADDRESS_RECORD_MARKER_LOWER = NO_ADDRESS_RECORD_NAV_ERROR_MARKER.lower()
_UNREACHABLE_HOST_MARKER_LOWER = UNREACHABLE_HOST_NAV_ERROR_MARKER.lower()
# Without the exception, only the driver message inside FailedToNavigateToUrl's own sentence counts: other
# text (a model-written outcome reason, the navigated URL) can mention a transport code the proxy never raised.
_NAV_FAILURE_DRIVER_MESSAGE_RE = re.compile(r"failed to navigate to url \S+\. error message: (.*)", re.DOTALL)
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]*://\S+")
# Throttle or block wording is never an LLM provider failure. In a browser-agent reason it is the site's own page
# (bot protection); in an integration's reason it is the called service throttling us (a website error).
_SITE_THROTTLE_RE = re.compile(
    r"\brate[\s-]?limit|too many requests|requested too many times|\b(?:http|status(?: code)?|error)\s*:?\s*429\b"
)
_SITE_FORBIDDEN_RE = re.compile(r"\b403 (?:error|forbidden)\b|\b(?:http|status(?: code)?|error)\s*:?\s*403\b")
# Our own solve_captcha replies ("no captcha challenge was detected") reach model-written reasons, and saying no captcha
# was there is not evidence one blocked the run; a captcha solved and then rejected still counts.
_FAILED_SOLVE_NEARBY = r"(?![^.;]{0,25}\b(?:solv|solution|token|answer|respon|result))"
_ABSENT_CAPTCHA_MENTION_RE = re.compile(
    r"\bsolve_captcha\b(?=[^.;]{0,80}?\b(?:found nothing|no (?:\w+ )?(?:captcha|challenge)(?: \w+){0,2} (?:detected|found|present))\b)"
    + r"|\bthere (?:is|was|were) no (?:re|h)?captcha"
    + _FAILED_SOLVE_NEARBY
    + r"|\bno (?:visible |active |interactive |blocking )?(?:re|h)?captcha"
    + _FAILED_SOLVE_NEARBY
    + r"(?=[^.;]{0,40}?\b(?:detected|found|present|visible|shown|exposed)\b)"
)
# Integration, vault and storage APIs report their own quota or status, which no site produced. Each "<block_type>
# block failed|terminated|timed out" prefix (loops, conditionals and workflow triggers forward their child's) is read
# before the reason it wraps, and an unlisted block type counts as an integration so a new one is never labeled bot
# protection.
_BLOCK_FAILURE_PREFIX_RE = re.compile(
    r"\s*([a-z][a-z0-9_]*) block (?:failed|terminated|timed out)\b(?:\.\s*(?:failure reason|reason):\s*)?"
)
_BROWSER_AGENT_BLOCK_TYPES = frozenset(
    {"task", "task_v2", "navigation", "extraction", "login", "action", "validation", "file_download", "goto_url"}
)
_BLOCK_WRAPPER_TYPES = frozenset({"for_loop", "while_loop", "conditional", "workflow_trigger"})
# A code block drives the page, so a CAPTCHA it reports is the site's even though it is not a browser-agent block.
_PAGE_DRIVING_CODE_BLOCK_TYPES = frozenset({"code"})
# Our own code writes these before a task starts, so no browser agent wrote the text that follows.
_PRE_TASK_FAILURE_PREFIXES = (
    "failed to download file from google drive",
    "setup workflow failed",
    "failed to initialize workflow run context",
)
# Run setup and context initialization fail before any page loads; their reasons are credential-vault and API errors.
# The "failed to send" entries name their producer, because a task's own reason can open with a bare "Failed to send".
_NON_SITE_FAILURE_PREFIXES = (
    *_PRE_TASK_FAILURE_PREFIXES,
    "google sheets ",
    "reconnect the google account",
    "http request failed",
    "failed to send human interaction email",
    "failed to send webhook",
    "failed to send downloaded file",
    "failed to upload file to ",
    "1password ",
    "bitwarden ",
    "azure error:",
)
# Wording only our own LLM failure paths produce: every LLMProviderError message names "LLMProvider" whatever the
# cause class, and the max-steps summary says "LLM service errors".
_LLM_ORIGIN_TEXT_MARKERS = ("llm rate limit", "llmprovider", "ratelimiterror", "llm service error")
# The computer use agent's ending when a model request failed opens with this, whatever the status.
_LLM_PROVIDER_FAILURE_MARKER = "the model provider "


def _non_agent_block_type(reason: str) -> tuple[str | None, str]:
    """The first prefixed block type that is neither a browser agent nor a wrapper, and the reason it prefixes."""
    while prefix := _BLOCK_FAILURE_PREFIX_RE.match(reason):
        block_type = prefix.group(1)
        if block_type not in _BROWSER_AGENT_BLOCK_TYPES and block_type not in _BLOCK_WRAPPER_TYPES:
            return block_type, reason
        reason = reason[prefix.end() :]
    return None, reason.lstrip()


def _is_non_site_failure(reason: str) -> bool:
    block_type, inner_reason = _non_agent_block_type(reason)
    return block_type is not None or inner_reason.startswith(_NON_SITE_FAILURE_PREFIXES)


# Narrower than _is_non_site_failure, because it removes an anti-bot label instead of adding one. A task's own
# failure reason can start with "Failed to send" in the model's words, and the task block retry loop reads it.
def _is_pageless_failure(reason: str) -> bool:
    block_type, inner_reason = _non_agent_block_type(reason)
    if block_type is not None:
        return block_type not in _PAGE_DRIVING_CODE_BLOCK_TYPES
    return inner_reason.startswith(_PRE_TASK_FAILURE_PREFIXES)


def _is_proxy_unreachable_target(reason: str, exception: Exception | None) -> bool:
    """Whether the run's proxy provider reported that the navigation target's host did not accept its connection."""
    # Same evidence split as the transport code below: the exception's type when it carries the code, else the marker
    # only where the driver message sits, since other text (a model-written reason) can quote the marker.
    if isinstance(exception, FailedToNavigateToUrl) and exception.nav_error_code:
        return isinstance(exception, UnreachableNavigationHost)
    driver_message = _NAV_FAILURE_DRIVER_MESSAGE_RE.search(reason)
    return driver_message is not None and _UNREACHABLE_HOST_MARKER_LOWER in driver_message.group(1)


def _proxy_transport_evidence(reason: str, exception: Exception | None) -> str | None:
    """The evidence source when a proxy transport error ended the navigation, else None."""
    # Checked before the code, which this failure keeps as the browser reported it.
    if _is_proxy_unreachable_target(reason, exception):
        return None
    if isinstance(exception, FailedToNavigateToUrl) and exception.nav_error_code:
        return "code_level" if exception.nav_error_code in PROXY_TRANSPORT_NAV_ERRORS else None
    if _NO_ADDRESS_RECORD_MARKER_LOWER in reason:
        return None
    driver_message = _NAV_FAILURE_DRIVER_MESSAGE_RE.search(reason)
    if driver_message is None:
        return None
    driver_text = _URL_RE.sub(" ", driver_message.group(1))
    return "keyword_match" if any(code in driver_text for code in _PROXY_TRANSPORT_CODES_LOWER) else None


def is_captcha_solve_failure(exception_name: str | None) -> bool:
    """Whether an action result's recorded exception type is a CaptchaSolveError.

    Subclasses are walked at call time because solver integrations register their failures (loop breaker,
    timeout) as subclasses when imported, and an action result keeps only the class name.
    """
    if not exception_name:
        return False
    pending: list[type[CaptchaSolveError]] = [CaptchaSolveError]
    while pending:
        error_type = pending.pop()
        if error_type.__name__ == exception_name:
            return True
        pending.extend(error_type.__subclasses__())
    return False


def classify_from_failure_reason(
    failure_reason: str | None,
    exception: Exception | None = None,
    fallback_to_unknown: bool = False,
    exception_name: str | None = None,
    unsolved_captcha_exception: str | None = None,
) -> list[dict] | None:
    """Classify failure from failure_reason text and/or exception type.

    Returns list of categories sorted by confidence, or None if no classification.

    ``exception_name`` classifies from a bare exception class name when the instance is
    unavailable — e.g. a Temporal activity failure whose cause type only crosses the
    serialization boundary as a string. Ignored when ``exception`` is provided.

    ``unsolved_captcha_exception`` names a captcha-solve failure the run was still stuck on when
    it ended. It outranks a BROWSER_ERROR: a browser lost while the run is blocked by a captcha
    only reports how the run stopped, not why it failed.

    When ``fallback_to_unknown`` is True and no keywords match, returns a single
    UNKNOWN category instead of None.  Use True for paths that are *always* failures
    (exception, max_steps, max_retries).  Use False (the default) for terminate paths
    where the absence of a classification may simply mean the termination was
    user-guided / expected.

    Categories (17):
        ANTI_BOT_DETECTION, PROXY_ERROR, BROWSER_ERROR, NAVIGATION_FAILURE,
        PAGE_LOAD_TIMEOUT, ELEMENT_STATE_TIMEOUT, AUTH_FAILURE, LLM_ERROR, CREDENTIAL_ERROR,
        DATA_EXTRACTION_FAILURE, ELEMENT_NOT_FOUND, WRONG_PAGE_STATE,
        MAX_STEPS_EXCEEDED, LLM_REASONING_ERROR, INFRASTRUCTURE_ERROR,
        PARAMETER_BINDING_ERROR, UNKNOWN
    """
    if not failure_reason and not exception and not exception_name:
        return None

    reason = (failure_reason or "").lower()
    auth_scan_reason = _SELECTOR_PAYLOAD_RE.sub(" ", reason)
    exc_name = type(exception).__name__ if exception else (exception_name or "")

    categories: list[dict] = []

    # Bot detection / CAPTCHA — use specific phrases to avoid false positives
    _auth_context_keywords = ["login", "auth", "password", "permission", "credential"]
    _has_auth_context = any(kw in auth_scan_reason for kw in _auth_context_keywords)
    _antibot_keywords = [
        "captcha",
        "cloudflare",
        "turnstile",
        "bot detect",
        "bot block",
        "ip block",
        "request block",
        "anti-bot",
        "human verification",
        "verify you are human",
    ]
    # "access denied" is ambiguous: it can be bot blocking OR auth failure.
    # Only treat it as bot detection when there are no auth-related keywords nearby.
    # Note: in Skyvern's context, failure_reason is LLM-generated from page observations,
    # so RBAC-style messages like "Access denied: insufficient privileges" are unlikely.
    # If this becomes a false-positive source, consider further narrowing (e.g. requiring
    # "access denied" appears without ANY qualifier, or adding more exclusion keywords).
    if not _has_auth_context:
        _antibot_keywords.append("access denied")

    _is_llm_exception = any(kw in exc_name for kw in ["LLM", "APIError", "RateLimit"])
    _is_provider_failure = _LLM_PROVIDER_FAILURE_MARKER in reason
    _has_llm_origin_text = _is_provider_failure or any(marker in reason for marker in _LLM_ORIGIN_TEXT_MARKERS)
    _is_llm_origin = _is_llm_exception or _has_llm_origin_text
    _is_non_site = _is_non_site_failure(reason)
    _has_throttle_wording = bool(_SITE_THROTTLE_RE.search(reason))
    # A 403 is ambiguous like "access denied": with auth context it is a permission failure, not a bot block.
    _is_site_block = (
        not _is_llm_origin
        and not _is_non_site
        and (_has_throttle_wording or (not _has_auth_context and bool(_SITE_FORBIDDEN_RE.search(reason))))
    )

    # "http_request block failed" contains "request block", so integration failures skip the keyword list.
    antibot_scan_reason = _ABSENT_CAPTCHA_MENTION_RE.sub(" ", reason)
    if not _is_pageless_failure(reason) and any(kw in antibot_scan_reason for kw in _antibot_keywords):
        categories.append(
            {
                "category": FailureCategory.ANTI_BOT_DETECTION.value,
                "confidence_float": 0.7,
                "reasoning": "Keywords matched in failure reason",
                # Provenance marker: a keyword match is not positive challenge
                # evidence, so evidence-gated consumers must not assert on it.
                "evidence_source": "keyword_only",
            }
        )
    elif _is_site_block:
        categories.append(
            {
                "category": FailureCategory.ANTI_BOT_DETECTION.value,
                "confidence_float": 0.7,
                "reasoning": "Site rate-limit or 403 wording in failure reason",
                "evidence_source": "keyword_only",
                # Lets runtime consumers keep treating this entry as they did before it was anti-bot.
                "reason_code": SITE_THROTTLE_REASON_CODE,
            }
        )
    # An integration or third-party API throttled our call: not our infrastructure, the model, or bot protection.
    elif _has_throttle_wording and _is_non_site and not _is_llm_origin:
        categories.append(
            {
                "category": FailureCategory.WEBSITE_ERROR.value,
                "confidence_float": 0.7,
                "reasoning": "External service rate-limit wording in an integration failure reason",
                "evidence_source": "keyword_match",
                "reason_code": EXTERNAL_SERVICE_THROTTLE_REASON_CODE,
            }
        )

    # Proxy errors — check before browser errors so proxy failures don't fall into BROWSER_ERROR.
    # The exception name may contain "Browser" (e.g. UnknownErrorWhileCreatingBrowserContext) but the
    # root cause is proxy pool exhaustion or proxy connectivity failure.
    _proxy_exc_keywords = ["NoProxy", "ProxyError", "GetOutboundIP"]
    _proxy_reason_keywords = ["no proxy available", "proxy unavailable", "failed to get outbound ip"]
    _proxy_transport_evidence_source = _proxy_transport_evidence(reason, exception)
    _is_proxy_transport = _proxy_transport_evidence_source is not None
    if any(kw in exc_name for kw in _proxy_exc_keywords) or any(kw in reason for kw in _proxy_reason_keywords):
        categories.append(
            {
                "category": FailureCategory.PROXY_ERROR.value,
                "confidence_float": 0.9,
                "reasoning": f"Exception: {exc_name}" if exc_name else "Keywords matched",
            }
        )

    # The category names the failed hop, not who runs it: a customer-supplied proxy URL fails the same way.
    elif _is_proxy_transport:
        categories.append(
            {
                "category": FailureCategory.PROXY_ERROR.value,
                "confidence_float": 0.9,
                "reason_code": PROXY_TRANSPORT_FAILED_REASON_CODE,
                "evidence_source": _proxy_transport_evidence_source,
                "reasoning": "Browser reported a proxy transport error",
            }
        )

    # Browser errors — only match if not already classified as PROXY_ERROR above
    elif any(kw in exc_name for kw in ["Browser", "CDP", "TargetClosed"]) or any(
        kw in reason for kw in ["browser context closed", "page closed", "browser crash"]
    ):
        categories.append(
            {
                "category": FailureCategory.BROWSER_ERROR.value,
                "confidence_float": 0.9,
                "reasoning": f"Exception: {exc_name}" if exc_name else "Keywords matched",
            }
        )

    # Navigation failure
    if not _is_proxy_transport and (
        "FailedToNavigateToUrl" in exc_name
        or any(kw in reason for kw in ["failed to navigate", "404", "redirect loop"])
    ):
        navigation_failure = {
            "category": FailureCategory.NAVIGATION_FAILURE.value,
            "confidence_float": 0.9,
            "reasoning": f"Exception: {exc_name}" if "FailedToNavigate" in exc_name else "Keywords matched",
        }
        if _is_proxy_unreachable_target(reason, exception):
            navigation_failure["reason_code"] = PROXY_TARGET_UNREACHABLE_REASON_CODE
        categories.append(navigation_failure)

    # Infrastructure timeout — a Temporal activity / heartbeat timeout finalizes the run from
    # the worker layer (a stalled activity or worker interruption), not a site/page-load issue.
    # Classify before PAGE_LOAD_TIMEOUT so these don't masquerade as site slowness.
    _is_infra_timeout = bool(_INFRA_TIMEOUT_RE.search(reason))
    if _is_infra_timeout:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.9,
                "reasoning": "Activity/heartbeat timeout finalized the run",
            }
        )

    # The secure CodeBlock runner was unreachable from the pool this run landed on, so the block
    # failed closed without executing any user code. That is a deploy-topology fault.
    if "secure codeblock runner is unavailable" in reason:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.95,
                "reason_code": "secure_codeblock_runner_unavailable",
                "reasoning": "Secure CodeBlock runner was unreachable",
            }
        )

    # The framed relay can exhaust the child address-space limit while it receives inputs,
    # before executing the block. Its message is distinct from a user-code memory limit.
    if "codeblock inputs exhausted the sandbox memory limit before the block started" in reason:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.95,
                "reason_code": "secure_codeblock_input_memory_limit",
                "reasoning": "Secure CodeBlock sandbox ran out of memory before executing the block",
            }
        )

    # The runner's fail-closed message for its internal faults (protocol errors, handshake
    # failures, runner-side exceptions); user code cannot author this literal.
    if "secure codeblock runner failed before completing" in reason:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.95,
                "reason_code": "secure_codeblock_runner_internal",
                "reasoning": "Secure CodeBlock runner failed internally before completing",
            }
        )

    # The sandbox child died without delivering a result. Usually a pod/deploy fault (child OOM
    # and blocked operations get their own codes first), but user code can still self-terminate
    # the interpreter, so confidence stays below the unambiguous runner arms.
    if "secure codeblock sandbox process exited" in reason:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.6,
                "reason_code": "secure_codeblock_sandbox_exited",
                "reasoning": "Secure CodeBlock sandbox child process died before completing",
            }
        )

    # The worker process running the run died mid-flight (container restart; in practice an OOM
    # kill) and its replacement failed the orphaned activity with this typed cause. Keyed on the cause,
    # never on reason text, so a reason that merely quotes the wording is not pinned on the worker.
    if exc_name == WORKER_CONTAINER_RESTARTED_REASON_CODE:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.95,
                "reason_code": WORKER_CONTAINER_RESTARTED_REASON_CODE,
                "reasoning": "Worker container restarted mid-run",
            }
        )

    # Runner-slot contention, not a fault; the distinct reason_code keeps it separable from
    # real runner failures in analytics.
    if "codeblock runner is already executing another codeblock" in reason:
        categories.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.9,
                "reason_code": "secure_codeblock_runner_busy",
                "reasoning": "Secure CodeBlock runner was busy with another CodeBlock",
            }
        )

    _is_timeout = "Timeout" in exc_name or "timeout" in reason
    _is_element_state_timeout = _is_timeout and bool(_ELEMENT_OPERATION_RE.search(reason))

    # Element-state timeout — a locator operation that never reached the state it waited for.
    if _is_element_state_timeout:
        categories.append(
            {
                "category": FailureCategory.ELEMENT_STATE_TIMEOUT.value,
                "confidence_float": 0.85,
                "reason_code": "locator_wait_for_timeout",
                "reasoning": "Locator operation timed out waiting for element state",
            }
        )

    # Page load timeout
    if _is_timeout and not _is_infra_timeout and not _is_element_state_timeout:
        categories.append(
            {
                "category": FailureCategory.PAGE_LOAD_TIMEOUT.value,
                "confidence_float": 0.8,
                "reasoning": f"Exception: {exc_name}" if "Timeout" in exc_name else "Timeout in failure reason",
            }
        )

    # Auth failure — also catches "access denied" when auth context is present. Selector payloads
    # are stripped above, so a genuine auth message keeps its signal even alongside a locator timeout.
    if any(kw in auth_scan_reason for kw in ["login fail", "authentication fail", "auth fail", "mfa", "password"]) or (
        "access denied" in auth_scan_reason and _has_auth_context
    ):
        categories.append(
            {
                "category": FailureCategory.AUTH_FAILURE.value,
                "confidence_float": 0.7,
                "reasoning": "Keywords matched",
            }
        )

    # Credential error
    if "Bitwarden" in exc_name or any(
        kw in reason
        for kw in [
            "credential not found",
            "missing credential",
            "username not found by key",
            "password not found by key",
            "secret not found by key",
        ]
    ):
        categories.append(
            {
                "category": FailureCategory.CREDENTIAL_ERROR.value,
                "confidence_float": 0.8,
                "reasoning": f"Exception: {exc_name}" if "Bitwarden" in exc_name else "Keywords matched",
            }
        )

    # LLM error
    # Free text says "rate limit" about a site's page as well, so it counts only with LLM-origin wording.
    if _is_llm_exception or _is_provider_failure or ("rate limit" in reason and _has_llm_origin_text):
        categories.append(
            {
                "category": FailureCategory.LLM_ERROR.value,
                "confidence_float": 0.9,
                "reasoning": f"Exception: {exc_name}" if exc_name else "Keywords matched",
            }
        )

    # Scraping / data extraction failure
    if "ScrapingFailed" in exc_name or any(kw in reason for kw in ["scraping", "extraction fail", "empty extraction"]):
        categories.append(
            {
                "category": FailureCategory.DATA_EXTRACTION_FAILURE.value,
                "confidence_float": 0.7,
                "reasoning": f"Exception: {exc_name}" if "Scraping" in exc_name else "Keywords matched",
            }
        )

    # Element not found
    if "ElementNotFound" in exc_name or any(kw in reason for kw in ["element not found", "no matching element"]):
        categories.append(
            {
                "category": FailureCategory.ELEMENT_NOT_FOUND.value,
                "confidence_float": 0.8,
                "reasoning": f"Exception: {exc_name}" if "ElementNotFound" in exc_name else "Keywords matched",
            }
        )

    # Wrong page state
    if any(kw in reason for kw in ["unexpected page", "wrong page", "blank page"]):
        categories.append(
            {
                "category": FailureCategory.WRONG_PAGE_STATE.value,
                "confidence_float": 0.6,
                "reasoning": "Keywords matched",
            }
        )

    # Max steps exceeded
    if any(kw in reason for kw in ["max steps", "maximum steps", "max number of", "step limit"]):
        categories.append(
            {
                "category": FailureCategory.MAX_STEPS_EXCEEDED.value,
                "confidence_float": 0.9,
                "reasoning": "Keywords matched",
            }
        )

    # LLM reasoning error (wrong action, hallucination)
    if any(kw in reason for kw in ["wrong action", "invalid action", "hallucin"]):
        categories.append(
            {
                "category": FailureCategory.LLM_REASONING_ERROR.value,
                "confidence_float": 0.6,
                "reasoning": "Keywords matched",
            }
        )

    # Internal configuration mismatch — not a site/selector failure.
    _param_binding_keywords = [
        "should have already been set through workflow run parameters",
        "should have already been set through workflow run context init",
        "pre-run invariant: workflow_definition and persisted parameter rows disagree",
    ]
    if any(kw in reason for kw in _param_binding_keywords):
        categories.append(
            {
                "category": FailureCategory.PARAMETER_BINDING_ERROR.value,
                "confidence_float": 0.95,
                "reasoning": "Keywords matched",
            }
        )

    if unsolved_captcha_exception and any(
        category["category"] == FailureCategory.BROWSER_ERROR.value for category in categories
    ):
        categories.append(
            {
                "category": FailureCategory.ANTI_BOT_DETECTION.value,
                "confidence_float": 0.95,
                "reason_code": UNSOLVED_CAPTCHA_BEFORE_BROWSER_LOSS_REASON_CODE,
                "reasoning": f"Exception: {unsolved_captcha_exception} before the browser was lost",
                "evidence_source": "exception_type",
            }
        )

    if not categories:
        if fallback_to_unknown:
            return [
                {
                    "category": FailureCategory.UNKNOWN.value,
                    "confidence_float": 0.5,
                    "reasoning": "No keyword match found",
                }
            ]
        return None

    # Stamp provenance from classifier-owned fields; raw failure text is not a provenance code.
    # Explicit sources (including anti-bot keyword_only) take priority over bounded reason codes.
    for category in categories:
        explicit = category.get("evidence_source")
        if isinstance(explicit, str) and explicit in _EVIDENCE_SOURCES:
            continue
        if _bounded_reason_code(category):
            category["evidence_source"] = "reason_code"
        elif str(category.get("reasoning", "")).startswith("Exception:"):
            category["evidence_source"] = "exception_type"
        else:
            category["evidence_source"] = "keyword_match"

    # Sort by confidence descending
    categories.sort(key=lambda x: x["confidence_float"], reverse=True)
    return categories


# (keywords, case-sensitive, category, confidence, evidence_source), in the order classify_from_failure_reason appends
# entries when the failure reason is a fixed message naming the exception, so both give the same list.
_EXCEPTION_NAME_RULES: tuple[tuple[tuple[str, ...], bool, FailureCategory, float, str], ...] = (
    (("captcha", "cloudflare", "turnstile"), False, FailureCategory.ANTI_BOT_DETECTION, 0.7, "keyword_only"),
    (("NoProxy", "ProxyError", "GetOutboundIP"), True, FailureCategory.PROXY_ERROR, 0.9, "exception_type"),
    (("Browser", "CDP", "TargetClosed"), True, FailureCategory.BROWSER_ERROR, 0.9, "exception_type"),
    (("FailedToNavigateToUrl",), True, FailureCategory.NAVIGATION_FAILURE, 0.9, "exception_type"),
    (("404",), False, FailureCategory.NAVIGATION_FAILURE, 0.9, "keyword_match"),
    (("Timeout",), True, FailureCategory.PAGE_LOAD_TIMEOUT, 0.8, "exception_type"),
    (("timeout",), False, FailureCategory.PAGE_LOAD_TIMEOUT, 0.8, "keyword_match"),
    (("password", "mfa"), False, FailureCategory.AUTH_FAILURE, 0.7, "keyword_match"),
    (("Bitwarden",), True, FailureCategory.CREDENTIAL_ERROR, 0.8, "exception_type"),
    (("LLM", "APIError", "RateLimit"), True, FailureCategory.LLM_ERROR, 0.9, "exception_type"),
    (("Scraping",), True, FailureCategory.DATA_EXTRACTION_FAILURE, 0.7, "exception_type"),
    (("scraping",), False, FailureCategory.DATA_EXTRACTION_FAILURE, 0.7, "keyword_match"),
    (("ElementNotFound",), True, FailureCategory.ELEMENT_NOT_FOUND, 0.8, "exception_type"),
    (("hallucin",), False, FailureCategory.LLM_REASONING_ERROR, 0.6, "keyword_match"),
)


_KEYWORD_REASONING = {
    FailureCategory.ANTI_BOT_DETECTION: "Keywords matched in failure reason",
    FailureCategory.PAGE_LOAD_TIMEOUT: "Timeout in failure reason",
}


def failure_category_for_exception_name(exception_name: str) -> list[dict]:
    """Categories for a failure known only by its exception class name or typed cause code, read from the name alone.

    For finalizers whose failure reason is a fixed message about that cause, such as an activity failure that
    crossed the Temporal boundary or a run whose worker restarted."""
    entries: list[dict] = []
    seen: set[FailureCategory] = set()
    for keywords, case_sensitive, category, confidence, evidence_source in _EXCEPTION_NAME_RULES:
        name = exception_name if case_sensitive else exception_name.lower()
        # One entry per category, and a proxy name is not also a browser failure.
        if category in seen or (category is FailureCategory.BROWSER_ERROR and FailureCategory.PROXY_ERROR in seen):
            continue
        if any(kw in name for kw in keywords):
            seen.add(category)
            entries.append(
                {
                    "category": category.value,
                    "confidence_float": confidence,
                    "reasoning": f"Exception: {exception_name}"
                    if evidence_source == "exception_type"
                    else _KEYWORD_REASONING.get(category, "Keywords matched"),
                    "evidence_source": evidence_source,
                }
            )
    if exception_name == WORKER_CONTAINER_RESTARTED_REASON_CODE:
        entries.append(
            {
                "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
                "confidence_float": 0.95,
                "reason_code": WORKER_CONTAINER_RESTARTED_REASON_CODE,
                "reasoning": "Worker container restarted mid-run",
                "evidence_source": "reason_code",
            }
        )
    if not entries:
        return [
            {"category": FailureCategory.UNKNOWN.value, "confidence_float": 0.5, "reasoning": "No keyword match found"}
        ]
    entries.sort(key=lambda entry: entry["confidence_float"], reverse=True)
    return entries


# ── Infra-failure attribution (SKY-16588) ─────────────────────────────────────
# Derives one bounded internal attribution document from the typed failure_category
# above; introduces no second classifier. Persisted to workflow_runs.failure_attribution
# for internal reliability analysis only — never exposed to customers, never carrying raw
# failure text.

# Bump when the taxonomy or the category->component mapping below changes, so a frozen
# coverage baseline stays reproducible per classifier_version.
CLASSIFIER_VERSION = 15
FAILURE_ATTRIBUTION_SCHEMA_VERSION = 1

# Bounded sentinels — neither is an infra component id.
UNATTRIBUTED = "unattributed"  # classifier ran and abstained
NON_INFRA = "non_infra"  # positive evidence the outcome is site/agent/customer-owned

# A component is asserted only above this primary-category confidence; weaker signals abstain.
_MIN_ATTRIBUTION_CONFIDENCE = 0.7

# Shared with typed run emitters; dynamic/user-defined categories remain excluded.
_FAILURE_CATEGORY_LITERALS = frozenset(category.value for category in FailureCategory)
# Labels only the model failure classifier writes (a real business reason in the target system or the run's inputs).
# They stay out of FailureCategory, whose membership decides how model-written task categories are read (ADR 0028).
BUSINESS_OUTCOME_CATEGORY = "BUSINESS_OUTCOME"
MODEL_ONLY_FAILURE_CATEGORIES = frozenset({BUSINESS_OUTCOME_CATEGORY})
# Written only from a code block's recorded failure, and kept out of FailureCategory for the same reason.
CODE_BLOCK_ERROR_CATEGORY = "CODE_BLOCK_ERROR"


def partition_failure_categories(value: Any) -> tuple[list[dict], list[str]]:
    """Keep exact taxonomy values; map any non-empty invalid-only response to UNKNOWN."""
    kept: list[dict] = []
    rejected: list[str] = []
    for entry in value if isinstance(value, list) else ():
        if not isinstance(entry, dict):
            continue
        name = entry.get("category")
        if not isinstance(name, str):
            continue
        if name not in _FAILURE_CATEGORY_LITERALS:
            rejected.append(name)
            continue
        kept.append(entry)
    if isinstance(value, list) and value and not kept:
        kept = [
            {
                "category": FailureCategory.UNKNOWN.value,
                "confidence_float": 0.5,
                "reasoning": "Model returned no recognized failure category",
            }
        ]
    return kept, rejected


def bounded_failure_categories(value: Any) -> list[dict]:
    """``value``'s entries narrowed to this taxonomy; see partition_failure_categories."""
    kept, rejected = partition_failure_categories(value)
    if rejected:
        LOG.warning(
            "Dropped model-written failure categories outside the known taxonomy",
            rejected_category_count=len(rejected),
            kept_category_count=len(kept),
        )
    return kept


# Persisted failure_category reason codes are separate from HTTP error codes, even where their values match.
# Bounded reason codes emitted by out-of-module terminal producers. Defined here as the single
# source of truth so a producer and this allowlist cannot drift: the browser-lease seam
# (skyvern/forge/sdk/workflow/service.py::_browser_lease_failure_category) imports these.
BROWSER_SESSION_CLOSED_REASON_CODE = "browser_session_closed"
BROWSER_SESSION_STARTUP_TIMEOUT_REASON_CODE = "browser_session_startup_timeout"
BROWSER_SESSION_EXPIRED_BEFORE_RUN_REASON_CODE = "browser_session_expired_before_run"
PROXY_TRANSPORT_FAILED_REASON_CODE = "proxy_transport_failed"
PROXY_TARGET_UNREACHABLE_REASON_CODE = "proxy_target_unreachable"
WORKER_CONTAINER_RESTARTED_REASON_CODE = "worker_container_restarted"
UNSOLVED_CAPTCHA_BEFORE_BROWSER_LOSS_REASON_CODE = "unsolved_captcha_before_browser_loss"
SITE_THROTTLE_REASON_CODE = "site_throttle"
EXTERNAL_SERVICE_THROTTLE_REASON_CODE = "external_service_throttle"
SIGN_IN_FORM_VISIBLE_REASON_CODE = "sign_in_form_visible"
MAILBOX_NEEDS_RECONNECT_REASON_CODES: dict[MailboxProvider, str] = {
    "gmail": "gmail_needs_reconnect",
    "outlook": "outlook_needs_reconnect",
}
SAVED_PROFILE_SIGNED_OUT_REASON_CODE = "saved_profile_signed_out"
# Marks a primary entry written by the model-based failure classifier, so a reader can tell it from a rule's.
FAILURE_CLASSIFIER_V2_REASON_CODE = "failure_classifier_v2"
# Marks a classifier's label for one failure text; the run-level label replaces it, and run-level readers skip it.
FAILURE_CLASSIFIER_TEXT_REASON_CODE = "failure_classifier_text"
CLASSIFIER_LABEL_REASON_CODES = frozenset({FAILURE_CLASSIFIER_V2_REASON_CODE, FAILURE_CLASSIFIER_TEXT_REASON_CODE})
CODE_BLOCK_EXCEPTION_REASON_CODE = "code_block_exception"
CODE_BLOCK_RUNNER_ERROR_REASON_CODE = "secure_codeblock_runner_error"
CODE_BLOCK_LOST_BROWSER_REASON_CODE = "code_block_lost_browser"
CODE_BLOCK_RECORD_REASON_CODES = frozenset(
    {CODE_BLOCK_EXCEPTION_REASON_CODE, CODE_BLOCK_RUNNER_ERROR_REASON_CODE, CODE_BLOCK_LOST_BROWSER_REASON_CODE}
)
_CODE_BLOCK_RECORDS: dict[CodeBlockFailureKind, dict[str, Any]] = {
    CodeBlockFailureKind.user_exception: {
        "category": CODE_BLOCK_ERROR_CATEGORY,
        "confidence_float": 1.0,
        "reason_code": CODE_BLOCK_EXCEPTION_REASON_CODE,
        "evidence_source": "reason_code",
        "reasoning": "The code block's own code failed",
    },
    CodeBlockFailureKind.runner_error: {
        "category": FailureCategory.INFRASTRUCTURE_ERROR.value,
        "confidence_float": 1.0,
        "reason_code": CODE_BLOCK_RUNNER_ERROR_REASON_CODE,
        "evidence_source": "reason_code",
        "reasoning": "Skyvern's code runner stopped the code block",
    },
}
_CODE_BLOCK_LOST_BROWSER_RECORD = {
    "category": FailureCategory.BROWSER_ERROR.value,
    "confidence_float": 1.0,
    "reason_code": CODE_BLOCK_LOST_BROWSER_REASON_CODE,
    "evidence_source": "reason_code",
    "reasoning": "The browser was lost while the code block ran",
}
# Categories a recorded exception contradicts, so its record goes ahead of them.
_OVERRULED_BY_CODE_BLOCK_EXCEPTION = (
    FailureCategory.PARAMETER_BINDING_ERROR.value,
    FailureCategory.UNKNOWN.value,
    FailureCategory.INFRASTRUCTURE_ERROR.value,
)
# Categories that name the same cause as one of Skyvern's own records, or a closer one, so the record goes behind them.
_KEPT_AHEAD_OF_CODE_BLOCK_RECORD: dict[str, tuple[str, ...]] = {
    CODE_BLOCK_RUNNER_ERROR_REASON_CODE: (FailureCategory.INFRASTRUCTURE_ERROR.value,),
    CODE_BLOCK_LOST_BROWSER_REASON_CODE: (
        FailureCategory.BROWSER_ERROR.value,
        FailureCategory.ANTI_BOT_DETECTION.value,
    ),
}
# The user-defined errors a task v2 root's own failure summary matched, carried for the run's errors[] output.
TASK_V2_ROOT_USER_ERRORS_REASON_CODE = "task_v2_root_user_errors"
_MAX_ROOT_USER_ERRORS = 10
HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE = "har_anti_bot_diagnostic"
# Diagnostics and bookkeeping that are never the run's category; the root user errors entry repeats another one's.
_NEVER_PRIMARY_REASON_CODES = frozenset(
    {HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE, FINAL_HAR_USER_MATCH_REASON_CODE, TASK_V2_ROOT_USER_ERRORS_REASON_CODE}
)
# Task, workflow run and task v2 statuses a final diagnostic may annotate; never completed or canceled.
DIAGNOSABLE_FAILURE_STATUSES = frozenset({"failed", "terminated", "timed_out"})

# ANTI_BOT_DETECTION entries carrying one of these are labels only: runtime consumers must treat the
# failure exactly as they did before it was labeled anti-bot. Code that acts on a failure_category it
# reads (or hands to a model) must go through without_output_only_labels or skip these entries.
OUTPUT_ONLY_ANTI_BOT_REASON_CODES = frozenset(
    {UNSOLVED_CAPTCHA_BEFORE_BROWSER_LOSS_REASON_CODE, SITE_THROTTLE_REASON_CODE, HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE}
)
# Entries of any category carrying one of these are labels for the run page; the same scrub hides them.
OUTPUT_ONLY_LABEL_REASON_CODES = frozenset(
    {
        SIGN_IN_FORM_VISIBLE_REASON_CODE,
        *MAILBOX_NEEDS_RECONNECT_REASON_CODES.values(),
        SAVED_PROFILE_SIGNED_OUT_REASON_CODE,
        TASK_V2_ROOT_USER_ERRORS_REASON_CODE,
        FINAL_HAR_USER_MATCH_REASON_CODE,
        # The model classifier's label is for the run page and API; runtime readers keep following the rule
        # classifier's entries (ADR 0028).
        FAILURE_CLASSIFIER_V2_REASON_CODE,
        FAILURE_CLASSIFIER_TEXT_REASON_CODE,
        *CODE_BLOCK_RECORD_REASON_CODES,
    }
)


V3_MODEL_VERDICT_REASON_CODE = "model_verdict"
V3_EXTRACTION_MISSING_REASON_CODE = "extraction_missing"
V3_BROWSER_CONNECTION_LOST_REASON_CODE = "browser_connection_lost"
# Not a V3 stop name: the block's output and the run keep it, and no classifier's label replaces it.
DOWNLOAD_CUT_SHORT_REASON_CODE = "download_cut_short"
# The check, or the model's own verdict, that ended a Task V3 task, by name. Only the task records it: a task block's
# output, which the workflow run, templates and Ember read, carries the reason's classification in its place.
V3_STOP_CATEGORIES: dict[str, FailureCategory] = {
    V3_MODEL_VERDICT_REASON_CODE: FailureCategory.UNKNOWN,
    "page_refresh_exhausted": FailureCategory.UNKNOWN,
    "answer_basis_hold_bound": FailureCategory.UNKNOWN,
    "no_outcome": FailureCategory.UNKNOWN,
    "completion_gate": FailureCategory.UNKNOWN,
    "browser_lost": FailureCategory.BROWSER_ERROR,
    V3_BROWSER_CONNECTION_LOST_REASON_CODE: FailureCategory.BROWSER_ERROR,
    "llm_call_failed": FailureCategory.LLM_ERROR,
    V3_EXTRACTION_MISSING_REASON_CODE: FailureCategory.DATA_EXTRACTION_FAILURE,
}
V3_STOP_REASON_CODES = frozenset(V3_STOP_CATEGORIES)


def has_reason_code(category: object, codes: frozenset[str]) -> bool:
    """Whether the entry carries one of ``codes``. A block output's author can store any JSON value as the reason code,
    and an unhashable one would raise in a bare membership test."""
    reason_code = category.get("reason_code") if isinstance(category, dict) else None
    return isinstance(reason_code, str) and reason_code in codes


def is_v3_stop_entry(category: object) -> bool:
    return has_reason_code(category, V3_STOP_REASON_CODES)


def with_sign_in_form_visible(categories: list[dict] | None) -> list[dict]:
    """Append a record that the failure stopped on a visible sign-in form. Appending keeps the primary entry, which
    attribution, run tags and metrics read, and WRONG_PAGE_STATE has no runtime reader (ADR 0028)."""
    sign_in = {
        "category": FailureCategory.WRONG_PAGE_STATE.value,
        "confidence_float": 0.9,
        "reason_code": SIGN_IN_FORM_VISIBLE_REASON_CODE,
        "reasoning": "A sign-in form was showing on the page when the block failed",
    }
    return [*(categories or []), sign_in]


def with_mailbox_needs_reconnect(categories: list[dict] | None, provider: MailboxProvider) -> list[dict]:
    # CREDENTIAL_ERROR would trigger credential fallback even as a secondary entry.
    return with_diagnostic_entry(
        categories,
        {
            "category": FailureCategory.WRONG_PAGE_STATE.value,
            "confidence_float": 1.0,
            "reason_code": MAILBOX_NEEDS_RECONNECT_REASON_CODES[provider],
            "reasoning": MAILBOX_NEEDS_RECONNECT_REASONS[provider],
        },
    )


def with_saved_profile_signed_out(categories: list[dict] | None) -> list[dict] | None:
    """``categories`` with its sign-in form entry marked as a saved profile to sign in again, or None if it has none;
    only that reason code changes, and no runtime decision reads it (ADR 0028). AUTH_FAILURE and CREDENTIAL_ERROR do
    not count: keyword matches, author-declared codes and vault lookups produce them without any sign-in page."""
    entries = categories or []
    index = next(
        (
            i
            for i, entry in enumerate(entries)
            if isinstance(entry, dict) and entry.get("reason_code") == SIGN_IN_FORM_VISIBLE_REASON_CODE
        ),
        None,
    )
    if index is None:
        return None
    tagged = list(entries)
    tagged[index] = {
        **entries[index],
        "reason_code": SAVED_PROFILE_SIGNED_OUT_REASON_CODE,
        "reasoning": "The run started from a saved browser profile no credential backs, and stopped at a sign-in",
    }
    return tagged


def with_diagnostic_entry(categories: list | None, entry: dict[str, Any]) -> list:
    """``categories`` with ``entry`` replacing any earlier entry of its reason code, so a repeated cleanup leaves one;
    appended, so the primary entry every runtime reader uses is unchanged."""
    kept = [c for c in categories or [] if not (isinstance(c, dict) and c.get("reason_code") == entry["reason_code"])]
    return [*kept, entry]


def with_root_user_errors(categories: list[dict] | None, user_errors: list[dict[str, Any]]) -> list[dict] | None:
    """``categories`` with the root's matched user errors appended after every entry. The entry repeats the primary's
    category, skipping a model label entry, so readers of the category set (credential fallback) see the same run."""
    primary = next((c for c in categories or [] if not has_reason_code(c, CLASSIFIER_LABEL_REASON_CODES)), None)
    if not categories or primary is None or not user_errors:
        return categories
    entry = {
        "category": primary.get("category"),
        "confidence_float": primary.get("confidence_float"),
        "reason_code": TASK_V2_ROOT_USER_ERRORS_REASON_CODE,
        "reasoning": "User-defined errors the run's failure summary matched",
        "user_errors": user_errors[:_MAX_ROOT_USER_ERRORS],
    }
    return [*categories, entry]


def has_classifier_primary(categories: object) -> bool:
    """Whether ``categories[0]`` is a classifier entry; an output-only label there is not a primary to follow, unless
    it is a code block's record or the list holds a classifier label."""
    return (
        isinstance(categories, list)
        and bool(categories)
        and isinstance(categories[0], dict)
        and (
            not is_output_only_entry(categories[0])
            or has_reason_code(categories[0], CODE_BLOCK_RECORD_REASON_CODES)
            or any(has_reason_code(c, CLASSIFIER_LABEL_REASON_CODES) for c in categories)
        )
    )


def is_early_guess(category: object) -> bool:
    """Whether the entry was only read from one failure text. Keyword evidence with a reason code is a typed entry."""
    if not isinstance(category, dict):
        return False
    reason_code = category.get("reason_code")
    return reason_code == FAILURE_CLASSIFIER_TEXT_REASON_CODE or (
        not reason_code and category.get("evidence_source") in ("keyword_only", "keyword_match")
    )


def is_internal_outcome(category: object) -> bool:
    """Whether the entry is the model classifier's BUSINESS_OUTCOME answer, the only one stored without a category. A
    reader that does not know the entry, such as an older API image, then shows no category instead of the label."""
    return (
        isinstance(category, dict)
        and category.get("reason_code") == FAILURE_CLASSIFIER_V2_REASON_CODE
        and category.get("category") is None
    )


def with_internal_outcome(categories: list[dict] | None, outcome: dict[str, Any]) -> list[dict] | None:
    """``categories`` with ``outcome``, less its category, ahead of the early guesses, which credential fallback still
    reads, and behind every entry that can still be the run's category; a list that has one is returned unchanged.
    None when no early guess leads or runtime readers would see the remaining entries in another order. A code block's
    record is placed again once ``outcome`` is in."""
    if not categories or any(is_internal_outcome(c) for c in categories):
        return categories or None
    records = [c for c in categories if has_reason_code(c, CODE_BLOCK_RECORD_REASON_CODES)]
    entries = [c for c in categories if not has_reason_code(c, CODE_BLOCK_RECORD_REASON_CODES)]
    if not entries or not is_early_guess(entries[0]):
        return None
    kept: list[dict] = []
    behind: list[dict] = []
    for entry in entries:
        if isinstance(entry, dict) and entry.get("reason_code") == FAILURE_CLASSIFIER_TEXT_REASON_CODE:
            continue
        hidden = is_early_guess(entry) or has_reason_code(entry, _NEVER_PRIMARY_REASON_CODES)
        (behind if hidden else kept).append(entry)
    merged = [*kept, {**outcome, "category": None}, *behind]
    if without_output_only_categories(merged) != without_output_only_categories(categories):
        return None
    return place_code_block_record([*merged, *records])


def with_code_block_failure(
    categories: list[dict] | None, failure_kind: CodeBlockFailureKind | None, *, lost_browser: bool = False
) -> list[dict] | None:
    """``categories`` with the record of a failed code block's kind in its place; a kind without one changes nothing."""
    record = _CODE_BLOCK_RECORDS.get(failure_kind) if failure_kind else None
    if record is None:
        return categories
    return place_code_block_record(
        [*(categories or []), {**(_CODE_BLOCK_LOST_BROWSER_RECORD if lost_browser else record)}]
    )


def place_code_block_record(categories: list[dict] | None) -> list[dict] | None:
    """``categories`` with a code block's record first when it overrules the entry it would follow, else last. The
    entries runtime readers see keep their order (ADR 0028), and a list placed once is returned as is."""
    record = next((c for c in categories or [] if has_reason_code(c, CODE_BLOCK_RECORD_REASON_CODES)), None)
    if not categories or record is None or categories[0] is record:
        return categories
    rest = [c for c in categories if c is not record]
    rules = [c for c in rest if not has_reason_code(c, CLASSIFIER_LABEL_REASON_CODES)]
    if isinstance(code := _first_category(rules), str) and code not in _FAILURE_CATEGORY_LITERALS:
        # The workflow author's own error code, which customers match on exactly.
        return rest
    without_guess = [c for c in rest if not has_reason_code(c, frozenset({FAILURE_CLASSIFIER_TEXT_REASON_CODE}))]
    if record["reason_code"] == CODE_BLOCK_EXCEPTION_REASON_CODE:
        followed = _first_category(rest)
        leads = followed is None or followed in _OVERRULED_BY_CODE_BLOCK_EXCEPTION
    else:
        # These two records name the cause themselves, so a guess read from the message adds nothing.
        rest = without_guess
        leads = _first_category(rest) not in _KEPT_AHEAD_OF_CODE_BLOCK_RECORD[record["reason_code"]]
    return [record, *without_guess] if leads else [*rest, record]


def _first_category(categories: list[dict]) -> object:
    return categories[0].get("category") if categories and isinstance(categories[0], dict) else None


def customer_failure_category(categories: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """``categories`` as API payloads show them: an internal outcome is left out, with the guesses it retracts."""
    public = without_final_har_user_match(categories)
    if not public or not any(is_internal_outcome(c) for c in public):
        return public
    return [
        c
        for c in public
        if not (
            is_internal_outcome(c)
            or is_early_guess(c)
            or (isinstance(c, dict) and c.get("reason_code") == TASK_V2_ROOT_USER_ERRORS_REASON_CODE)
        )
    ] or None


def is_output_only_entry(category: object) -> bool:
    return has_reason_code(category, OUTPUT_ONLY_LABEL_REASON_CODES) or (
        isinstance(category, dict)
        and category.get("category") == FailureCategory.ANTI_BOT_DETECTION.value
        and has_reason_code(category, OUTPUT_ONLY_ANTI_BOT_REASON_CODES)
    )


def final_har_user_mapping_digest(error_code_mapping: dict[str, str] | None) -> str | None:
    """A digest of the mapping a final match read, so a write can tell the mapping it answered is still current."""
    if not error_code_mapping:
        return None
    return hashlib.sha256(json.dumps(error_code_mapping, sort_keys=True).encode()).hexdigest()


def _final_har_user_match_entry(categories: object) -> dict[str, Any] | None:
    for category in categories if isinstance(categories, list) else []:
        if is_final_har_user_match_entry(category):
            return category
    return None


def final_har_user_match_spent(categories: object, identity: dict[str, Any]) -> bool:
    """Whether this execution's one match was already claimed. ``identity`` names the execution only, so a later
    change of mapping or of the row it is read from never buys the execution another request."""
    entry = _final_har_user_match_entry(categories)
    return entry is not None and entry.get("identity") == identity


def final_har_user_match_claimed(categories: object, identity: dict[str, Any], source: dict[str, Any]) -> bool:
    entry = _final_har_user_match_entry(categories)
    return (
        entry is not None
        and entry.get("identity") == identity
        and entry.get("source") == source
        and entry.get("state") == "claimed"
    )


def with_final_har_user_match_claim(categories: list | None, identity: dict[str, Any], source: dict[str, Any]) -> list:
    return with_diagnostic_entry(
        categories,
        {"reason_code": FINAL_HAR_USER_MATCH_REASON_CODE, "identity": identity, "source": source, "state": "claimed"},
    )


def with_final_har_user_match_result(
    categories: list | None,
    identity: dict[str, Any],
    source: dict[str, Any],
    inserted: list[str],
    user_errors: list[dict[str, Any]] | None = None,
) -> list:
    """The claim marked done. ``inserted`` names only the task rows the match itself added, which a reset removes;
    ``user_errors`` holds a workflow run's matched rows, which its response projects."""
    entry: dict[str, Any] = {
        "reason_code": FINAL_HAR_USER_MATCH_REASON_CODE,
        "identity": identity,
        "source": source,
        "state": "done",
        "inserted": inserted,
    }
    if user_errors is not None:
        entry["user_errors"] = user_errors
    return with_diagnostic_entry(categories, entry)


def final_har_user_match_inserted(categories: object) -> list[str]:
    entry = _final_har_user_match_entry(categories)
    inserted = entry.get("inserted") if entry else None
    return [code for code in inserted if isinstance(code, str)] if isinstance(inserted, list) else []


def without_output_only_categories(categories: list) -> list:
    return [category for category in categories if not is_output_only_entry(category)]


def without_output_only_labels(value: Any) -> Any:
    """``value`` with output-only entries removed from every ``failure_category`` list in it; customer
    data shaped like a category elsewhere is left alone, and a value with no marked entry is returned as is."""
    return _scrub_output_only_labels(value) if _has_output_only_label(value) else value


# Iterative and copy-free: every registered block output pays this walk, and almost none carry a marked entry.
def _has_output_only_label(value: Any) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            categories = item.get("failure_category")
            if isinstance(categories, list) and any(is_output_only_entry(c) for c in categories):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _scrub_output_only_labels(value: Any) -> Any:
    if isinstance(value, list):
        return [_scrub_output_only_labels(item) for item in value]
    if isinstance(value, dict):
        return {
            key: without_output_only_categories(item)
            if key == "failure_category" and isinstance(item, list)
            else _scrub_output_only_labels(item)
            for key, item in value.items()
        }
    return value


# The only reason_code literals persisted attribution recognizes; unknown values are dropped,
# not copied. secure_codeblock_*/locator_wait_for_timeout/site_throttle/external_service_throttle are emitted by
# classify_from_failure_reason above (same file); the browser-session codes are emitted by the browser-lease producer.
_REASON_CODE_LITERALS = frozenset(
    {
        "secure_codeblock_runner_unavailable",
        "secure_codeblock_input_memory_limit",
        "secure_codeblock_runner_internal",
        "secure_codeblock_sandbox_exited",
        "secure_codeblock_runner_busy",
        "locator_wait_for_timeout",
        BROWSER_SESSION_CLOSED_REASON_CODE,
        BROWSER_SESSION_STARTUP_TIMEOUT_REASON_CODE,
        BROWSER_SESSION_EXPIRED_BEFORE_RUN_REASON_CODE,
        PROXY_TRANSPORT_FAILED_REASON_CODE,
        PROXY_TARGET_UNREACHABLE_REASON_CODE,
        SITE_THROTTLE_REASON_CODE,
        EXTERNAL_SERVICE_THROTTLE_REASON_CODE,
        UNSOLVED_CAPTCHA_BEFORE_BROWSER_LOSS_REASON_CODE,
        WORKER_CONTAINER_RESTARTED_REASON_CODE,
        SIGN_IN_FORM_VISIBLE_REASON_CODE,
        *MAILBOX_NEEDS_RECONNECT_REASON_CODES.values(),
        SAVED_PROFILE_SIGNED_OUT_REASON_CODE,
        HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE,
        FAILURE_CLASSIFIER_V2_REASON_CODE,
        DOWNLOAD_CUT_SHORT_REASON_CODE,
        *CODE_BLOCK_RECORD_REASON_CODES,
    }
)

# Categories whose evidence is a typed exception / bounded reason_code map to an owning
# infra component. INFRASTRUCTURE_ERROR is resolved separately via its reason_code.
# PARAMETER_BINDING_ERROR is an internal configuration mismatch, owned by the worker (v1).
_INFRA_COMPONENT_BY_CATEGORY = {
    "PROXY_ERROR": "proxy",
    "BROWSER_ERROR": "browser",
    "LLM_ERROR": "llm",
    "PARAMETER_BINDING_ERROR": "worker",
}

# Categories that positively indicate a site/agent/customer-owned outcome rather than
# infrastructure, mapping to the explicit non_infra sentinel (never a component).
_NON_INFRA_CATEGORIES = {
    "MAX_STEPS_EXCEEDED",
    "BUDGET_EXHAUSTED",
    "WEBSITE_ERROR",
    "ELEMENT_NOT_FOUND",
    "DATA_EXTRACTION_FAILURE",
    "LLM_REASONING_ERROR",
    "WRONG_PAGE_STATE",
    "BROWSER_SESSION_EXPIRED",
    "BUSINESS_OUTCOME",
    "CODE_BLOCK_ERROR",
}


def _safe_confidence(primary: dict) -> float:
    """Confidence as a finite float; malformed/None/non-finite values abstain at 0.0.

    Terminal finalization must never fail because a historical row carried a bad value.
    Non-finite values (``nan``/``inf``/``-inf``) are coerced to 0.0: NaN would otherwise
    slip past the ``< _MIN_ATTRIBUTION_CONFIDENCE`` threshold (every comparison with NaN is
    False) and serialize as invalid JSON that Postgres rejects under strict ``allow_nan=False``.
    """
    raw = primary.get("confidence_float", 0.0)
    # bool is an int subclass, so float(True) == 1.0 would otherwise pass as a valid score.
    if isinstance(raw, bool):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    # A confidence is a probability-like score: a finite value in [0, 1]. Anything else
    # (nan/inf, a count like 2, a huge float) is malformed and abstains at 0.0 rather than
    # persisting a corrupt score or letting an out-of-range value clear the attribution threshold.
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        return 0.0
    return value


def _bounded_category(primary: dict) -> str | None:
    """The primary category only if it is a known string literal; otherwise None (dropped).

    A non-string value (list/dict is unhashable, or any other type) is dropped without a
    membership lookup, so this cannot raise ``TypeError`` and terminal derivation never fails.
    """
    if is_internal_outcome(primary):
        return BUSINESS_OUTCOME_CATEGORY
    category = primary.get("category")
    return (
        category
        if isinstance(category, str)
        and category in _FAILURE_CATEGORY_LITERALS | MODEL_ONLY_FAILURE_CATEGORIES | {CODE_BLOCK_ERROR_CATEGORY}
        else None
    )


def _bounded_reason_code(primary: dict) -> str | None:
    """The reason_code only if it is a known string literal; otherwise None (dropped)."""
    reason_code = primary.get("reason_code")
    return reason_code if isinstance(reason_code, str) and reason_code in _REASON_CODE_LITERALS else None


# Bounded provenance codes for how the primary category was determined. keyword_match is
# reserved for categories a keyword scan actually matched; code_level is a category emitted
# directly by typed producers (e.g. Task V3 BUDGET_EXHAUSTED, _llm_error_category) with no
# keyword/exception/reason_code evidence — never mislabel those as keyword_match.
_EVIDENCE_SOURCES = frozenset({"none", "keyword_only", "keyword_match", "exception_type", "reason_code", "code_level"})


def _attribution_evidence_source(primary: dict) -> str:
    """Bounded provenance code for the primary category — never raw reasoning text.

    A no-match UNKNOWN (or an unrecognized category) has no positive signal, so it is ``none``.
    An explicit bounded ``evidence_source`` stamped by a producer wins. Otherwise the source is
    inferred: a bounded reason code, an ``Exception:`` reasoning, or a keyword-scan reasoning
    (classify_from_failure_reason marks keyword matches). A directly-emitted typed category with
    none of those is ``code_level`` — not ``keyword_match``, since no keyword scan occurred.
    """
    category = _bounded_category(primary)
    if category is None or category == "UNKNOWN":
        return "none"
    explicit = primary.get("evidence_source")
    if isinstance(explicit, str) and explicit in _EVIDENCE_SOURCES:
        return explicit
    if _bounded_reason_code(primary):
        return "reason_code"
    reasoning = str(primary.get("reasoning") or "")
    if reasoning.startswith("Exception:"):
        return "exception_type"
    if "keyword" in reasoning.lower():
        return "keyword_match"
    return "code_level"


def _primary_infra_component(primary: dict | None) -> str:
    if primary is None:
        return UNATTRIBUTED
    # A bare keyword match is not positive evidence of a component (or of non_infra).
    if primary.get("evidence_source") == "keyword_only":
        return UNATTRIBUTED
    if _safe_confidence(primary) < _MIN_ATTRIBUTION_CONFIDENCE:
        return UNATTRIBUTED
    category = _bounded_category(primary)
    if category is None:
        return UNATTRIBUTED
    if category == "INFRASTRUCTURE_ERROR":
        reason_code = _bounded_reason_code(primary) or ""
        return "codeblock" if reason_code.startswith("secure_codeblock") else "worker"
    if category in _INFRA_COMPONENT_BY_CATEGORY:
        return _INFRA_COMPONENT_BY_CATEGORY[category]
    if category in _NON_INFRA_CATEGORIES:
        return NON_INFRA
    return UNATTRIBUTED


def derive_failure_attribution(failure_category: list[dict] | None) -> dict[str, Any]:
    """Build the bounded internal attribution document for one non-success terminal run.

    Derives from the already-typed ``failure_category`` (highest-confidence entry first);
    introduces no second classifier. Callers persist this only for non-success terminal
    runs — completed/successful runs stay ``NULL``. Every field is a bounded code: the
    category and reason_code are dropped unless they match a known literal, so raw or
    dynamic text cannot be persisted by construction. Malformed rows (non-dict entry,
    bad confidence) abstain safely; this never raises.
    """
    try:
        # A historical/producer value may be a non-list (object or scalar); indexing it would
        # raise inside the terminal status transaction. Only a non-empty list is subscripted;
        # anything else abstains safely.
        primary = (
            next(
                (
                    c
                    for c in failure_category
                    if not (isinstance(c, dict) and c.get("reason_code") == FAILURE_CLASSIFIER_TEXT_REASON_CODE)
                ),
                None,
            )
            if isinstance(failure_category, list)
            else None
        )
        if not isinstance(primary, dict):
            primary = None
        document: dict[str, Any] = {
            "schema_version": FAILURE_ATTRIBUTION_SCHEMA_VERSION,
            "classifier_version": CLASSIFIER_VERSION,
            "failure_category": _bounded_category(primary) if primary else None,
            "primary_infra_component": _primary_infra_component(primary),
            "evidence_source": _attribution_evidence_source(primary) if primary else "none",
            "heuristic_confidence": _safe_confidence(primary) if primary else 0.0,
        }
        reason_code = _bounded_reason_code(primary) if primary else None
        if reason_code:
            document["reason_code"] = reason_code
        return document
    except Exception:
        # Never raise inside the terminal status transaction. The bounded guards above handle
        # every known malformed shape and produce the most specific document; this catch-all
        # makes the never-raises contract true by construction for any unforeseen shape,
        # abstaining rather than blocking the run's terminal status write. The abstain document
        # is byte-identical to a legitimate no-category run, so log here to keep an unforeseen
        # shape visible instead of silently degrading attribution.
        LOG.exception("Failed to derive failure attribution; abstaining")
        return _abstain_document()


def _abstain_document() -> dict[str, Any]:
    """The bounded document for a run the classifier cannot attribute (or a malformed input)."""
    return {
        "schema_version": FAILURE_ATTRIBUTION_SCHEMA_VERSION,
        "classifier_version": CLASSIFIER_VERSION,
        "failure_category": None,
        "primary_infra_component": UNATTRIBUTED,
        "evidence_source": "none",
        "heuristic_confidence": 0.0,
    }
