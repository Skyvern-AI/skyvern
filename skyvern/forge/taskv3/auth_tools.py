"""Auth/verification tools for the native Task V3 engine.

The tool-loop is LLM-driven, so — like the CUA engine — verification codes are resolved on demand:
the model recognizes a code field, calls ``get_verification_code``, and types the returned value.
A source that answers with a sign-in URL instead of a code is handled by ``open_verification_link``,
which opens the link backend-side; the URL is registered as model-hidden, so the model only ever
learns that the link was opened. Resolution reuses the shared ``otp_service`` waterfall (payload ->
credential TOTP -> webhook/email/DB poll), which routes cloud behavior through the ``AGENT_FUNCTION``
seam, so this module stays OSS-clean. Resolved values are registered for redaction from this task's
artifacts/logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Sequence
from urllib.parse import unquote_plus, urlsplit

import structlog

from skyvern.config import settings
from skyvern.exceptions import (
    MAILBOX_NEEDS_RECONNECT_REASONS,
    FailedToGetTOTPVerificationCode,
    MailboxNeedsReconnect,
    MailboxProvider,
    NoTOTPSecretFound,
    NoTOTPVerificationCodeFound,
    SkyvernHTTPException,
    UnresolvableHost,
)
from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.schemas.tasks import Task
from skyvern.forge.sdk.schemas.totp_codes import OTPType, RawTOTPCode, TOTPCode
from skyvern.forge.sdk.services.credentials import wait_for_fresh_totp_window
from skyvern.forge.taskv3.loop import (
    CODE_DELIVERED_DATA_KEY,
    CONVERSION_VERIFICATION_STATUS,
    REQUEST_RECORD_PAGE_TEXT_HEADER,
    ToolRefusal,
    ToolResult,
    ToolSpec,
)
from skyvern.forge.taskv3.opaque_refs import _MIN_REDACTED_QUERY_VALUE_CHARS, _OPAQUE_QUERY_VALUE_RE
from skyvern.forge.taskv3.pre_submit_capture import hide_url_query
from skyvern.forge.taskv3.tools import (
    NO_ONE_TIME_CODE_SOURCE,
    OBSERVE_URL_MAX_CHARS,
    PageProvider,
    TotpCodeAuthorizer,
    refuse_secret_url_on_unverified_host,
)
from skyvern.services.otp_email import EmailOTPVerificationContext
from skyvern.services.otp_service import (
    TYPED_IN_APP_SOURCE,
    MagicLinkSurfacing,
    OTPValue,
    RawOTPVerificationContext,
    WebhookOTPVerificationContext,
    extract_totp_from_navigation_inputs,
    has_otp_source,
    is_usable_credential_totp_placeholder,
    otp_sources_checked,
    resolve_otp_value,
)
from skyvern.utils.url_validators import strip_query_params, validate_fetch_url
from skyvern.webeye.actions.handler import (
    _register_runtime_otp_value_best_effort,
    generate_totp_value_from_secret,
    get_totp_secret_with_task,
)
from skyvern.webeye.internal_address_rules import refused_navigation
from skyvern.webeye.navigation import (
    driver_nav_error_code,
    explain_refused_redirect,
    goto_despite_interruption,
    record_task_nav_error_code,
    revalidate_redirect_chain,
)

LOG = structlog.get_logger()

_CODE_TOOL = "get_verification_code"
_LINK_TOOL = "open_verification_link"

# One tool call polls at most this long, so a call made before the page has sent the code (or while
# the source is still empty) returns and lets the model act instead of blocking the loop for the
# whole budget. While a person is asked for the code, one call waits for all that is left instead.
_PER_CALL_WAIT_SECONDS = 120.0
# A person may type the code as the wait ends. The run then needs this long to enter it and to finish.
_USE_CODE_SECONDS = 90.0
# The poll loop fetches once per 10s sleep, so a slice shorter than that would never fetch; a tail
# that small counts as spent.
_MIN_SLICE_SECONDS = 10.0
# How long a "no sign-in link yet" answer keeps the give-up hold armed. Past it the run has moved on and a
# non-complete verdict is about something else.
_NOT_YET_RECENCY_SECONDS = 180.0
# Termination is guaranteed by the budget shrinking under every productive deferral, but a slice may advance
# spend by as little as _MIN_SLICE_SECONDS. 8 >= ceil(900/120), so this never binds on the healthy path.
_MAX_GIVEUP_DEFERRALS = 8
# A body-less landing must not hold the tool for a full navigation timeout.
_BODY_TEXT_TIMEOUT_MS = 5000
# Chrome shows its error page a moment after it refused the load.
_ERROR_PAGE_WAIT_SECONDS = 1.0

_CODE_BUDGET_SPENT = "the verification code polling time is spent; no code arrived from the configured source."
_NEWER_CODE_BUDGET_SPENT = (
    "the verification code polling time is spent; no newer code arrived from the configured source."
)
_APP_ASKS_FOR_THE_CODE = (
    " A person started this run, so the app can also ask them to type the code: in the first call if nothing else can "
    "bring it, otherwise from the second call on. A call that asks them waits until the code is there or the polling "
    "time is over."
)

_NEW_CODE_ARGUMENT = {
    "new_code": {
        "type": "boolean",
        "description": (
            "True skips the code that an earlier call returned, and older ones, and waits for a newer one. Without "
            "it, a call can return the same code again while it is still valid."
        ),
    }
}

_CREDENTIAL_HAS_NO_CODE_SECRET = (
    "this credential has no usable one-time-code secret, so no code can be generated for it; "
    "get_verification_code fetches codes from this task's code source."
)

_CODE_CREDENTIAL_NOT_IN_USE = (
    "more than one saved credential in this task has a one-time-code field and none of them is in use yet; "
    "a code is generated for the credential in use."
)

_COMPLETION_BLOCKED = (
    "the sign-in link step never completed: no sign-in link was opened and no verification code was "
    "received (the source errored, refused, delivered nothing usable, or the polling budget ran out)."
)

_LINK_BUDGET_EXHAUSTED = (
    "verification polling budget exhausted: no sign-in link arrived from the configured verification "
    "source. Do not call open_verification_link again; finish the task as failed and say the sign-in "
    "link never became available."
)

_SIGN_IN_LINK_INSTEAD_OF_CODE = "it sent a sign-in link, which this run cannot open"

_MAGIC_LINK_REDIRECT = (
    "the verification source returned a sign-in link, not a code; open_verification_link opens it in this tab."
)

_CODE_INSTEAD_OF_LINK = (
    "a verification code arrived instead of a sign-in link; call get_verification_code to receive it."
)

_NO_LINK_AVAILABLE = (
    "no sign-in link is available for this task (the verification source returned nothing to open). "
    "Finish the task as failed and say the sign-in link never became available."
)

_NO_LINK_ONCE = (
    "no sign-in link available for this task right now (the verification source returned nothing to "
    "open). If the page sent one, call open_verification_link again."
)

_LINK_OPENED = (
    "opened the sign-in link in this tab. Observe the page to continue: it may be signed in already, it "
    "may still ask for a verification code (then call get_verification_code), or it may have rejected "
    "the link."
)

_PAGE_QUOTE_CHARS = 300

_LINK_REFUSED = (
    "the sign-in link was refused (its destination is not allowed); finish the task as failed and say "
    "the sign-in link could not be opened."
)

_PAGE_UNAVAILABLE = (
    "browser page unavailable; the sign-in link could not be opened. Call open_verification_link again "
    "once the page is usable; if it still cannot be opened, finish the task as failed."
)

_GUIDANCE = (
    "\n- If the page asks for a one-time / 2FA / verification code, call `get_verification_code` and "
    "`type` the returned value into the field. Never invent or guess a code."
)

_LINK_GUIDANCE = (
    "\n- If the page says it sent / emailed a sign-in LINK (not a code), call `open_verification_link`; "
    "do not ask for a code and never try to read or type the link yourself."
)


def _tool_name(expected_otp_type: OTPType) -> str:
    return _LINK_TOOL if expected_otp_type == OTPType.MAGIC_LINK else _CODE_TOOL


def _budget_spent(remaining_seconds: float) -> bool:
    return remaining_seconds <= 0 or remaining_seconds < _MIN_SLICE_SECONDS


def _time_left(remaining_seconds: float) -> str:
    if _budget_spent(remaining_seconds):
        return "no polling time remains"
    return f"about {remaining_seconds / 60.0:.1f} minutes of polling time remain"


def _about_minutes(elapsed: timedelta) -> str:
    minutes = round(elapsed.total_seconds() / 60)
    if minutes < 1:
        return "less than a minute"
    return f"about {minutes} minute{'s' if minutes > 1 else ''}"


def _code_not_yet(
    remaining_seconds: float, webhook_answers: str | None = None, sources: str = "", earlier_code: str = ""
) -> str:
    if _budget_spent(remaining_seconds):
        spent = _NEWER_CODE_BUDGET_SPENT if earlier_code else _CODE_BUDGET_SPENT
        answered = f" It answered: {webhook_answers}." if webhook_answers else ""
        return f"{spent}{answered}{sources}{earlier_code}"
    answers = f" ({webhook_answers})" if webhook_answers else ""
    newer = "newer " if earlier_code else ""
    return (
        f"no {newer}verification code has arrived yet{answers}; {_time_left(remaining_seconds)}.{sources}{earlier_code}"
    )


def _code_source_error(detail: str, remaining_seconds: float) -> str:
    return f"the verification code source returned an error ({detail}); {_time_left(remaining_seconds)}."


def _is_token_shaped(value: str) -> bool:
    return (
        len(value) >= _MIN_REDACTED_QUERY_VALUE_CHARS
        and _OPAQUE_QUERY_VALUE_RE.fullmatch(value) is not None
        # An address, a URL, a path, or a name lacks one of the two; tokens, hex, and base64 have both.
        and any(char.isalpha() for char in value)
        and any(char.isdigit() for char in value)
    )


def _register_opaque_values(context: SkyvernContext, raw: str) -> None:
    # Whether a value is opaque is decided on its decoded form, because percent-encoding hides what
    # the value actually is (``user%40example.test`` reads as a token, ``user@example.test`` does not).
    for pair in raw.split("&"):
        key, sep, value = pair.partition("=")
        if not sep:
            # A segment with no "=" (a bare token in a hash-router fragment) is the value itself.
            value = key
        decoded = unquote_plus(value)
        if not _is_token_shaped(decoded):
            continue
        # The encoded form is what a page or log echoes, the decoded one is what the browser reports.
        context.register_secret_value(decoded, hide_from_model=True)
        if value != decoded:
            context.register_secret_value(value, hide_from_model=True)


def _loggable_url(url: str | None) -> str | None:
    """The polling endpoint without its query, which carries the caller's own secret. `Task` holds this
    as an unvalidated string, so a URL the parser rejects must cost the field, never the record."""
    if not url:
        return None
    try:
        return strip_query_params(url) or None
    except Exception:
        return None


def _register_link_for_redaction(url: str) -> None:
    """Register the sign-in URL and its opaque query/fragment values as model-hidden secrets. Exact
    values only, so redaction can never match anything the URL did not literally contain."""
    context = skyvern_context.current()
    if context is None:
        return
    context.holds_sign_in_link = True
    context.register_secret_value(url, hide_from_model=True)
    if len(url) > OBSERVE_URL_MAX_CHARS:
        context.register_secret_value(url[:OBSERVE_URL_MAX_CHARS], hide_from_model=True)
    split = urlsplit(url)
    # SPA sign-in links carry the token in the fragment (#access_token=...), not the query.
    for part in (split.query, split.fragment):
        _register_opaque_values(context, part)


def _moved_back_text(status: int, visible_text: str, signal: str) -> str:
    context = skyvern_context.current()
    # Masked as the page holds it and again once whitespace is collapsed, which can join one; both before the window,
    # which could cut a hidden value into a piece the loop's whole-value mask no longer matches.
    mask = context.hide_from_model if context is not None else str
    collapsed = mask(" ".join(mask(visible_text).split()))
    at = collapsed.lower().find(signal)
    start = max(0, min(at - _PAGE_QUOTE_CHARS // 2, len(collapsed) - _PAGE_QUOTE_CHARS))
    window = collapsed[start : start + _PAGE_QUOTE_CHARS]
    return (
        f"opened the sign-in link in this tab. Its page answered HTTP {status}; part of its text is quoted "
        f'below. That text has the phrase "{signal}", so this tool then loaded the address the tab was at before the '
        f'link.{REQUEST_RECORD_PAGE_TEXT_HEADER} "{window}"'
    )


def _is_policy_refusal(error: Exception) -> bool:
    # UnresolvableHost is a BlockedHost subclass but means worker-side DNS failure, not policy.
    return isinstance(error, SkyvernHTTPException) and not isinstance(error, UnresolvableHost)


def _why_not_opened(error: Exception) -> str:
    """The cause without an address: both the validator's and Playwright's messages embed the sign-in URL."""
    if _is_policy_refusal(error):
        return "it led to an address that is not allowed here"
    return driver_nav_error_code(str(error)) or type(error).__name__


async def _navigate_back(page: Any, url: str, task_id: str) -> str | None:
    """Load ``url`` again. Returns why it did not load, or None."""
    try:
        # A page can send a signed-in user on to an address that is not allowed, as the link did.
        response = await explain_refused_redirect(
            goto_despite_interruption(page, url, timeout=settings.BROWSER_LOADING_TIMEOUT_MS), validate_fetch_url, page
        )
        await revalidate_redirect_chain(response, validate_fetch_url, page.goto)
    except Exception as exc:
        LOG.warning(
            "task_v3 open_verification_link return navigation failed",
            task_id=task_id,
            error_type=type(exc).__name__,
        )
        return _why_not_opened(exc)
    return None


async def _was_moved_to_refused_address(page: Any, since: float) -> bool:
    """Whether the page itself moved on to an address that the browser refused, which leaves an empty error page."""
    if refused_navigation(page, since) is None:
        return False
    give_up_at = time.monotonic() + _ERROR_PAGE_WAIT_SECONDS
    while not page.url.startswith("chrome-error:"):
        if time.monotonic() >= give_up_at:
            return False
        await asyncio.sleep(0.05)
    return True


def _session_evidence(
    page: Any,
    why_not_back: str | None,
    cookies_before: list[tuple[str, str, str, str]] | None,
    cookies_after: list[tuple[str, str, str, str]] | None,
) -> str:
    """Where the tab is now, and which cookies the link changed. A cookie's value can be the session, so names only."""
    if why_not_back is None:
        tab = "This tool then loaded the address the tab was at before the link; the tab is now at "
        tab += f"{hide_url_query(page.url)}."
    else:
        tab = f"The address the tab was at before the link did not load again ({why_not_back})."
    if cookies_before is None or cookies_after is None:
        return f"{tab} The browser's cookies could not be read."
    names = ", ".join(sorted({name for _, _, name, _ in set(cookies_after) - set(cookies_before)}))
    if not names:
        return f"{tab} No cookie is new or changed since the link was opened."
    context = skyvern_context.current()
    if context is not None:
        names = context.hide_from_model(names)
    return (
        f"{tab} The cookies whose names are quoted below are new or changed since the link was opened."
        f'{REQUEST_RECORD_PAGE_TEXT_HEADER} "{names[:_PAGE_QUOTE_CHARS]}"'
    )


class _ResponseWatch:
    """Records whether a main-frame navigation response arrived while a sign-in link was being opened.
    `seen` is None when the page offers no event hooks, so the caller fails open."""

    def __init__(self, page: Any) -> None:
        self._page = page
        self.seen: bool | None = None

    def _on_response(self, response: Any) -> None:
        # The origin document keeps issuing its own requests while the navigation is pending, so only
        # a main-frame navigation counts; an unreadable response fails open like an unreadable jar.
        try:
            request = response.request
            if not request.is_navigation_request() or request.frame != self._page.main_frame:
                return
        except Exception:
            pass
        self.seen = True

    def start(self) -> None:
        try:
            self._page.on("response", self._on_response)
        except Exception:
            self.seen = None
            return
        self.seen = False

    def stop(self) -> None:
        try:
            self._page.remove_listener("response", self._on_response)
        except Exception:
            pass


async def _cookie_jar(page: Any) -> list[tuple[str, str, str, str]] | None:
    """The context's cookies as comparable tuples, or None when they cannot be read."""
    try:
        cookies = await page.context.cookies()
    except Exception:
        return None
    return sorted((c.get("domain", ""), c.get("path", ""), c.get("name", ""), c.get("value", "")) for c in cookies)


class VerificationFailure(StrEnum):
    """Every condition `arm` narrates. Members are not one-per-site: BUDGET_EXHAUSTED is written both
    where a slice spends the last of the budget and where a later call finds it already spent."""

    BUDGET_EXHAUSTED = "budget_exhausted"
    NO_CODE_TWICE = "no_code_twice"
    NO_LINK_TWICE = "no_link_twice"
    SOURCE_ERRORED_TWICE = "source_errored_twice"
    LOOKUP_FAILED_TWICE = "lookup_failed_twice"
    MAGIC_LINK_UNSUPPORTED = "magic_link_unsupported"
    MAGIC_LINK_UNSUPPORTED_CACHED = "magic_link_unsupported_cached"
    VALUE_NOT_A_CODE = "value_not_a_code"
    VALUE_NOT_A_LINK = "value_not_a_link"
    PAGE_UNAVAILABLE = "page_unavailable"
    LINK_REFUSED = "link_refused"
    LINK_URL_UNUSABLE = "link_url_unusable"
    LINK_OPEN_FAILED = "link_open_failed"
    LINK_REJECTED_BY_SITE = "link_rejected_by_site"
    MAILBOX_NEEDS_RECONNECT = "mailbox_needs_reconnect"


@dataclass
class VerificationState:
    """Verification facts for one task: the polling budget, deliveries, and the last status the code tool
    reported. It gives the model no orders about codes; it refuses a completion on a run whose sign-in link
    never arrived or opened, and holds a give-up while the run still waits on a sign-in link."""

    # Excluded from the repr: the bound `block_finish` handed to the loop would otherwise carry
    # the task's navigation payload into any message that formats the callback.
    task: Task = field(repr=False)
    # A credential-generated code with less than this left in its TOTP step waits for the next step.
    totp_min_remaining_seconds: int = 0
    values_delivered: int = field(default=0, init=False)
    # The last code-tool answer that carried no code, or the type tool's refusal on a task with no code source. A
    # verification tool call, a delivery or a page action clears it; a model give-up reports it as its reason.
    last_status: str | None = field(default=None, init=False)
    # The block's credential scope, set by `build_auth_tools`; the type tool's refusal reads it.
    allowed_credential_parameter_keys: Sequence[str] | None = field(default=None, init=False)
    # Set with bind_credential_codes: a code typed from a credential's placeholder never reaches the model's view.
    hide_codes_from_model: bool = field(default=False, init=False)
    # Set when the latest verification answer asked the model to keep waiting for a sign-in link.
    link_wait_since: float | None = field(default=None, init=False)
    giveup_deferrals: int = field(default=0, init=False)
    # A finish that arrives with spend unchanged since the last hold means the model did not re-poll, so it stands.
    spend_at_last_giveup_deferral: float | None = field(default=None, init=False, repr=False)
    # The shared polling budget the tools draw down. `build_auth_tools` advances `polling_spent_seconds`
    # from its poll accounting.
    budget_seconds: float = field(
        default_factory=lambda: settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS * 60.0, init=False
    )
    polling_spent_seconds: float = field(default=0.0, init=False)
    # Set by the link tool's retryable answers and cleared when the source produces a value, so a re-ask
    # conversion can tell a sign-in link screen that may still be waiting from one the site skipped.
    awaiting_link_since: float | None = field(default=None, init=False)
    _armings: list[tuple[VerificationFailure, str]] = field(default_factory=list, init=False, repr=False)

    @property
    def link_failed(self) -> bool:
        return any(tool == _LINK_TOOL for _, tool in self._armings)

    @property
    def remaining_budget_seconds(self) -> float:
        return self.budget_seconds - self.polling_spent_seconds

    def arm(self, reason: VerificationFailure, tool: str) -> None:
        self._armings.append((reason, tool))
        try:
            LOG.warning(
                "task_v3 verification source failed",
                task_id=self.task.task_id,
                organization_id=self.task.organization_id,
                workflow_run_id=self.task.workflow_run_id,
                tool=tool,
                # str(), not .value: the swallow below must not be able to hide a caller that passed
                # something other than a member, which would otherwise stop narration silently.
                reason=str(reason),
                # The count at THIS arming, not a verdict: a value delivered later unblocks the run,
                # and no record is written when that happens. Reads as a bound, not as an outcome.
                values_delivered=self.values_delivered,
                arming_count=len(self._armings),
                # Masked to **** by `log_redaction.SENSITIVE_FIELDS` before rendering, as v1's is.
                # Carried for field parity with the step engine; the stripped URL is the triage handle.
                totp_identifier=self.task.totp_identifier,
                totp_verification_url=_loggable_url(self.task.totp_verification_url),
                # `strip_query_params` answers "" for a scheme-less or host-less string, which is
                # indistinguishable from an absent URL; this keeps a malformed polling URL visible.
                totp_verification_url_configured=bool(self.task.totp_verification_url),
            )
        except Exception:
            # Narration must never cost the tool its answer: an escape here would reach the model as a
            # bare tool_error, dropping the status and the page-state payload the link paths attach.
            pass

    def page_engaged(self) -> None:
        self.last_status = None

    def record_delivery(self, tool: str) -> None:
        self.values_delivered += 1
        self.last_status = None
        LOG.info(
            "task_v3 verification value delivered",
            task_id=self.task.task_id,
            organization_id=self.task.organization_id,
            workflow_run_id=self.task.workflow_run_id,
            tool=tool,
            values_delivered=self.values_delivered,
            polling_spent_seconds=round(self.polling_spent_seconds, 1),
            budget_seconds=self.budget_seconds,
        )

    async def resolve_totp_placeholder(self, placeholder: str, authorize: TotpCodeAuthorizer | None = None) -> str:
        """Turn a credential's TOTP placeholder, which resolves to a vault marker rather than a code, into
        the code its secret generates now. Like the step engine, any run credential's placeholder qualifies:
        the block's credential scope bounds the code tools, not typing. Refuses when the credential holds no
        usable TOTP secret, with the no-source status only when the task has no other code source. A code
        `authorize` refuses is neither registered nor counted as delivered."""
        code: str | None = None
        workflow_run_id = self.task.workflow_run_id
        usable = False
        owner_key: str | None = None
        if workflow_run_id and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
            workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
            usable = is_usable_credential_totp_placeholder(
                workflow_run_context,
                placeholder,
                active_credential_parameter_key=None,
                allowed_credential_parameter_keys=None,
            )
            owner_key = workflow_run_context.find_credential_parameter_key_for_secret(placeholder)
        if usable and owner_key is not None:
            try:
                totp_secret = get_totp_secret_with_task(self.task, placeholder)
                await wait_for_fresh_totp_window(totp_secret, min_remaining_seconds=self.totp_min_remaining_seconds)
                code = generate_totp_value_from_secret(totp_secret)
            except NoTOTPSecretFound:
                code = None
        if code is None:
            LOG.warning(
                "task_v3 credential one-time code unavailable",
                task_id=self.task.task_id,
                organization_id=self.task.organization_id,
                workflow_run_id=workflow_run_id,
                credential_usable=usable,
            )
            allowed = self.allowed_credential_parameter_keys
            if _code_source_can_produce(self.task, allowed) or _code_credential_not_in_use(self.task, allowed):
                raise ToolRefusal(_CREDENTIAL_HAS_NO_CODE_SECRET, error_class="no_one_time_code_source")
            self.last_status = NO_ONE_TIME_CODE_SOURCE
            raise ToolRefusal(NO_ONE_TIME_CODE_SOURCE, error_class="no_one_time_code_source")
        if authorize is not None and owner_key is not None:
            await authorize(code, owner_key)
        context = skyvern_context.current()
        if context is not None:
            context.register_secret_value(code, hide_from_model=self.hide_codes_from_model)
        # The workflow-run registry is what redacts the code from this run's other blocks and artifacts.
        _register_runtime_otp_value_best_effort(workflow_run_id, code)
        self.record_delivery("type")
        return code

    async def block_finish(self, status: str) -> str | None:
        """Refuses a completed claim once the sign-in link source terminally failed, and a re-ask conversion
        also while a sign-in link is still awaited; a value delivered at any point lifts both. Any other
        verdict is a give-up, held while a sign-in link is still awaited."""
        if status not in ("completed", CONVERSION_VERIFICATION_STATUS):
            return self._hold_link_giveup(status)
        if self.values_delivered:
            return None
        if self.link_failed or (status == CONVERSION_VERIFICATION_STATUS and self.awaiting_link_since is not None):
            return _COMPLETION_BLOCKED
        return None

    def _hold_link_giveup(self, status: str) -> str | None:
        if self.link_wait_since is None:
            return None
        remaining = self.remaining_budget_seconds
        reason: str | None = None
        if self._armings:
            reason = "source_failed"
        elif time.monotonic() - self.link_wait_since > _NOT_YET_RECENCY_SECONDS:
            reason = "stale"
        elif remaining < _MIN_SLICE_SECONDS:
            reason = "budget_spent"
        elif self.giveup_deferrals >= _MAX_GIVEUP_DEFERRALS:
            reason = "deferral_cap"
        elif (
            self.spend_at_last_giveup_deferral is not None
            and self.polling_spent_seconds <= self.spend_at_last_giveup_deferral
        ):
            reason = "unproductive"
        if reason is None:
            self.giveup_deferrals += 1
            self.spend_at_last_giveup_deferral = self.polling_spent_seconds
        try:
            LOG.info(
                "task_v3 verification give-up gate",
                task_id=self.task.task_id,
                organization_id=self.task.organization_id,
                workflow_run_id=self.task.workflow_run_id,
                tool=_LINK_TOOL,
                held=reason is None,
                reason=reason or "held",
                finish_status=status,
                polling_spent_seconds=round(self.polling_spent_seconds, 1),
                remaining_seconds=round(remaining, 1),
                budget_seconds=self.budget_seconds,
                giveup_deferrals=self.giveup_deferrals,
                values_delivered=self.values_delivered,
            )
        except Exception:
            # Narration must never cost the hold its verdict, for the same reason `arm` swallows.
            pass
        if reason is not None:
            return None
        return (
            f"about {remaining / 60.0:.1f} minutes of sign-in link polling budget remain and the sign-in link has "
            f"not arrived yet. Call {_LINK_TOOL} again to keep waiting for it. If the page never sent one you may "
            "re-request it; otherwise do not act on the page for this. Once the budget is spent the tool will say "
            "so; finish then and the verdict will stand."
        )


def _offered_code_source_can_produce(task: Task, allowed_credential_parameter_keys: Sequence[str] | None) -> bool:
    """Whether the code source `has_otp_source` found could yield a code: a payload code, a polling
    source, or a credential TOTP backed by a parseable secret. `has_otp_source` checks only the
    credential's shape, which a missing or invalid seed still passes."""
    payload_otp_value = extract_totp_from_navigation_inputs(task.navigation_payload)
    if payload_otp_value is not None and payload_otp_value.get_otp_type() == OTPType.TOTP:
        return True
    if (task.totp_verification_url or task.totp_identifier) and task.organization_id:
        return True
    workflow_run_id = task.workflow_run_id
    if not workflow_run_id or not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return False
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    context = skyvern_context.current()
    active_key = context.active_credential_parameter_key if context else None
    if active_key is not None and allowed_credential_parameter_keys is not None:
        active_key = active_key if active_key in allowed_credential_parameter_keys else None
    # has_otp_source already narrowed the candidates to exactly one credential (the active one, or the
    # sole TOTP-bearing one), so any usable candidate here is that credential.
    return any(
        isinstance(value, dict)
        and is_usable_credential_totp_placeholder(
            workflow_run_context,
            value.get("totp"),
            active_credential_parameter_key=active_key,
            allowed_credential_parameter_keys=allowed_credential_parameter_keys,
        )
        for value in workflow_run_context.values.values()
    )


def _code_source_can_produce(task: Task, allowed_credential_parameter_keys: Sequence[str] | None) -> bool:
    return has_otp_source(
        task, expected_otp_type=OTPType.TOTP, allowed_credential_parameter_keys=allowed_credential_parameter_keys
    ) and _offered_code_source_can_produce(task, allowed_credential_parameter_keys)


def _code_credential_not_in_use(task: Task, allowed_credential_parameter_keys: Sequence[str] | None) -> bool:
    """Several credentials in scope carry a TOTP field and none is active, so `has_otp_source` picks none of them,
    yet at least one could produce a code once it is the credential in use."""
    workflow_run_id = task.workflow_run_id
    if not workflow_run_id or not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return False
    context = skyvern_context.current()
    active_key = context.active_credential_parameter_key if context else None
    if active_key is not None and (
        allowed_credential_parameter_keys is None or active_key in allowed_credential_parameter_keys
    ):
        return False
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    placeholders = [
        value["totp"]
        for key, value in workflow_run_context.values.items()
        if isinstance(value, dict)
        and isinstance(value.get("totp"), str)
        and workflow_run_context.is_registered_credential_parameter_key(key)
        and (allowed_credential_parameter_keys is None or key in allowed_credential_parameter_keys)
    ]
    return len(placeholders) > 1 and any(
        is_usable_credential_totp_placeholder(
            workflow_run_context,
            placeholder,
            active_credential_parameter_key=None,
            allowed_credential_parameter_keys=allowed_credential_parameter_keys,
        )
        for placeholder in placeholders
    )


def _credential_totp_placeholder(task: Task, parameter_key: str | None) -> str | None:
    """The TOTP placeholder of the run credential ``parameter_key``, or None when it cannot be read."""
    workflow_run_id = task.workflow_run_id
    if (
        parameter_key is None
        or not workflow_run_id
        or not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id)
    ):
        return None
    value = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id).values.get(parameter_key)
    placeholder = value.get("totp") if isinstance(value, dict) else None
    return placeholder if isinstance(placeholder, str) else None


def _typed_code_facts(typed_at: datetime, *, returned_before: bool) -> str:
    age = datetime.utcnow() - typed_at
    left = timedelta(minutes=settings.TOTP_LIFESPAN_MINUTES) - age
    same = "; an earlier call returned this same code" if returned_before else ""
    return (
        f"\nA person typed the code in the app {_about_minutes(age)} ago{same}. The placeholder can be typed more than "
        f"once. Calls return this code for {_about_minutes(left)} more, unless a newer one arrives. A call with "
        "new_code=true skips it and waits for a newer one."
    )


@dataclass(frozen=True)
class _ReturnedCode:
    """The code that the code tool returned last, and what makes a later poll skip it."""

    returned_at: datetime
    row_id: str | None
    newer_than: datetime
    # Only for a code without a stored row: a person may type the same digits again, and that is a newer code.
    code_hash: str | None


def build_auth_tools(
    task: Task,
    page_provider: PageProvider | None = None,
    state: VerificationState | None = None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
    bind_credential_codes: bool = False,
    deadline_at: float | None = None,
    asks_person: bool = False,
) -> tuple[list[ToolSpec], str]:
    """Return (tools, system-prompt guidance) for verification handling. The code tool is always offered and
    answers with a status when no code source can produce a code; the link tool needs a link source and a
    page to navigate. `state`, if given, is mutated as the tools poll and deliver values; pass its
    `block_finish` to `make_finish_tool`. A caller with no use for that gate can omit `state` entirely.
    `bind_credential_codes` hands a code made from a credential's seed out as that credential's placeholder.
    `deadline_at` is the loop's end (time.monotonic clock); a wait for a typed code ends before it.
    With `asks_person` the app can ask a person for the code; only then do the tools say so and take `new_code`."""
    if state is None:
        state = VerificationState(task=task)
    state.allowed_credential_parameter_keys = allowed_credential_parameter_keys
    state.hide_codes_from_model = bind_credential_codes
    offer_link_tool = page_provider is not None and has_otp_source(
        task, expected_otp_type=OTPType.MAGIC_LINK, allowed_credential_parameter_keys=allowed_credential_parameter_keys
    )

    # The model re-calls after every empty answer, so the cumulative polling across this task's calls
    # is capped at VERIFICATION_CODE_POLLING_TIMEOUT_MINS (the step engine's single poll window). One
    # budget for both tools: they drain one source. Re-derived here rather than taken from the state's
    # default because a caller may have built the state before the setting was read.
    # Scope is this task, so each block of a workflow run draws its own budget. Deliberate, not
    # emergent: v1's poll sites start a fresh full window on every invocation (`poll_otp_value`
    # callers pass no `max_wait_seconds`), so a per-run cap here would be stricter than v1.
    state.budget_seconds = settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS * 60.0
    # A value one tool resolved that the other tool owns (the webhook source does not filter by type).
    cached_otp_value: OTPValue | None = None
    # Links opened or passed over, so a code poll never hands one of them, or an older link, back.
    spent_links: set[str] = set()
    first_poll_started_at: datetime | None = None
    # The stored row that the last delivering poll took its value from, if it was a stored one.
    delivered_row: TOTPCode | RawTOTPCode | None = None
    last_code: _ReturnedCode | None = None
    # Consecutive answers that delivered nothing: an exception, a bare None, or a slice whose webhook
    # polls were failing at its timeout. One says little about the source; a second in a row is a
    # verdict on it. Shared by both tools, like the budget, because they drain one source.
    empty_answer_streak = 0
    # The lost mailbox that an answer has named. The next call then waits for a person's code.
    lost_mailbox: MailboxProvider | None = None
    # Fresh per poll call, so a code poll never marks a link poll's email as already read.
    last_poll_contexts: (
        tuple[EmailOTPVerificationContext, RawOTPVerificationContext, WebhookOTPVerificationContext] | None
    ) = None

    def _sources_checked(expected_otp_type: OTPType) -> str:
        if not task.totp_identifier or last_poll_contexts is None:
            return ""
        email_context, raw_context, webhook_context = last_poll_contexts
        sources = otp_sources_checked(
            task.totp_identifier,
            expected_otp_type,
            email_context,
            raw_context,
            webhook_checked=webhook_context.responses > 0,
        )
        if not asks_person:
            return f" {sources}"
        # The other kind counts only while this task has not used one: the store still holds a used one.
        observed = email_context.observed_otp_types | raw_context.observed_otp_types
        arrived = ""
        if expected_otp_type == OTPType.TOTP and OTPType.MAGIC_LINK in observed and not spent_links:
            arrived = " A sign-in link has arrived."
        elif expected_otp_type == OTPType.MAGIC_LINK and OTPType.TOTP in observed and last_code is None:
            arrived = " A verification code has arrived."
        return f" {sources}{arrived}"

    def _earlier_code(skipped: _ReturnedCode | None) -> str:
        if last_code is None:
            return ""
        only_newer = "; this call looked only for newer ones" if skipped is not None else ""
        returned = _about_minutes(datetime.utcnow() - last_code.returned_at)
        return f" An earlier call returned a code {returned} ago{only_newer}."

    def _code_answer(text: str, *, arm: VerificationFailure | None = None) -> ToolResult:
        """A code-tool status that carries no code. Stays a ToolResult.error: the loop sends the model
        `content` only, and the error status routes a call that blocked for minutes through the
        batch-poisoning check, so a stale queued click cannot dispatch against a page that moved."""
        if arm is not None:
            state.arm(arm, _CODE_TOOL)
        state.last_status = text
        return ToolResult.error(text)

    def _budget_exhausted(expected_otp_type: OTPType) -> ToolResult:
        if expected_otp_type == OTPType.TOTP:
            return _code_answer(
                _code_not_yet(0.0, sources=_sources_checked(expected_otp_type), earlier_code=_earlier_code(None)),
                arm=VerificationFailure.BUDGET_EXHAUSTED,
            )
        state.arm(VerificationFailure.BUDGET_EXHAUSTED, _LINK_TOOL)
        return ToolResult.error(_LINK_BUDGET_EXHAUSTED)

    def _failed(
        message: str, *, reason: VerificationFailure, tool: str, data: dict[str, Any] | None = None
    ) -> ToolResult:
        """A terminal link-tool answer: the finish tool refuses a completed verdict from here on."""
        state.arm(reason, tool)
        return ToolResult.error(message, data=data)

    def _not_yet(
        expected_otp_type: OTPType,
        detail: str,
        elapsed_seconds: float,
        *,
        webhook_answers: str | None,
        skipped: _ReturnedCode | None,
    ) -> ToolResult:
        """A slice that timed out with nothing to hand over. `elapsed_seconds` is this slice's wait, which
        the caller's `finally` has not yet added to the running spend."""
        spent = state.polling_spent_seconds + elapsed_seconds
        remaining = max(0.0, state.budget_seconds - spent)
        tool = _tool_name(expected_otp_type)
        LOG.warning(
            "task_v3 verification poll slice timed out",
            task_id=task.task_id,
            organization_id=task.organization_id,
            workflow_run_id=task.workflow_run_id,
            tool=tool,
            polling_spent_seconds=round(spent, 1),
            remaining_seconds=round(remaining, 1),
            budget_seconds=state.budget_seconds,
        )
        spent_out = _budget_spent(remaining)
        if expected_otp_type == OTPType.TOTP:
            return _code_answer(
                _code_not_yet(remaining, webhook_answers, _sources_checked(expected_otp_type), _earlier_code(skipped)),
                arm=VerificationFailure.BUDGET_EXHAUSTED if spent_out else None,
            )
        state.awaiting_link_since = state.link_wait_since = time.monotonic()
        if spent_out:
            return _failed(
                f"no sign-in link available yet ({detail}), and the polling budget is now spent. Do not "
                f"call {tool} again; finish the task as failed and say the sign-in link never arrived.",
                reason=VerificationFailure.BUDGET_EXHAUSTED,
                tool=tool,
            )
        return ToolResult.error(
            f"no sign-in link available yet ({detail}); about {remaining / 60.0:.1f} minutes of polling "
            f"budget remain. If the page has not sent one, trigger it first, then call {tool} again."
            f"{_sources_checked(expected_otp_type) if asks_person else ''}"
        )

    def _code_empty(text: str, *, reason: VerificationFailure) -> ToolResult:
        nonlocal empty_answer_streak
        empty_answer_streak += 1
        return _code_answer(text, arm=reason if empty_answer_streak > 1 else None)

    def _empty_answer(once: str, terminal: str, *, reason: VerificationFailure) -> ToolResult:
        nonlocal empty_answer_streak
        empty_answer_streak += 1
        if empty_answer_streak > 1:
            return _failed(terminal, reason=reason, tool=_LINK_TOOL)
        state.awaiting_link_since = state.link_wait_since = time.monotonic()
        return ToolResult.error(once)

    def _mailbox_lost(
        provider: MailboxProvider,
        expected_otp_type: OTPType,
        time_left: float,
        *,
        other_inbox_connected: bool = False,
        waited_for_person: bool = False,
        skipped: _ReturnedCode | None = None,
    ) -> ToolResult:
        """The run's reason tells a person to reconnect; the model hears what can still bring the value in this run."""
        spent = _budget_spent(time_left)
        is_code = expected_otp_type == OTPType.TOTP
        if not is_code:
            # Not armed: the agent may still sign in another way, and only it can see whether that worked.
            state.awaiting_link_since = time.monotonic()
        elif spent or not other_inbox_connected:
            state.arm(VerificationFailure.MAILBOX_NEEDS_RECONNECT, _CODE_TOOL)
        reason = state.last_status = MAILBOX_NEEDS_RECONNECT_REASONS[provider]
        if spent:
            return ToolResult.error(reason)
        lost = f"Skyvern can't read the {provider.capitalize()} account that this login's mail goes to"
        if other_inbox_connected:
            return ToolResult.error(
                f"{lost}. Another inbox may still receive it; {_time_left(time_left)}."
                f"{_sources_checked(expected_otp_type)}"
            )
        value = "code" if is_code else "sign-in link"
        if waited_for_person:
            earlier_code = _earlier_code(skipped) if is_code else ""
            return ToolResult.error(
                f"No person has entered {'a newer' if earlier_code else 'the'} {value} yet; {_time_left(time_left)}."
                f"{earlier_code}"
            )
        return ToolResult.error(
            f"{lost} until a person reconnects it in Integrations. Call this again to wait for a person to enter the "
            f"{value}; {_time_left(time_left)}."
        )

    async def _poll(expected_otp_type: OTPType, skipped: _ReturnedCode | None = None) -> ToolResult | OTPValue:
        """One budget-accounted polling slice, for a newer code than `skipped` if given. A ToolResult is the
        model-facing answer to return as-is."""
        nonlocal first_poll_started_at, delivered_row, empty_answer_streak, last_poll_contexts, lost_mailbox
        remaining = state.remaining_budget_seconds
        if remaining < _MIN_SLICE_SECONDS:
            if lost_mailbox is not None:
                return _mailbox_lost(lost_mailbox, expected_otp_type, remaining)
            return _budget_exhausted(expected_otp_type)
        if first_poll_started_at is None:
            first_poll_started_at = datetime.utcnow()
        is_code = expected_otp_type == OTPType.TOTP
        # A code poll may hand back a sign-in link stored for this run since this task began, but only when
        # the link tool can open it.
        surface_magic_link = (
            MagicLinkSurfacing(created_after=task.created_at, spent_values=frozenset(spent_links))
            if is_code and offer_link_tool
            else None
        )
        email_context = EmailOTPVerificationContext(lost_mailbox_reported=lost_mailbox is not None)
        raw_context = RawOTPVerificationContext()
        webhook_context = WebhookOTPVerificationContext()
        last_poll_contexts = (email_context, raw_context, webhook_context)
        started = time.monotonic()
        slice_seconds = min(remaining, _PER_CALL_WAIT_SECONDS)
        person_seconds = remaining if deadline_at is None else min(remaining, deadline_at - started - _USE_CODE_SECONDS)
        charged: float | None = None

        def _charged() -> float:
            # An instant answer still costs a slice, so repeated calls reach the spent status in a bounded number.
            # Read once, so the time left the model is told matches the spend `finally` records.
            nonlocal charged
            if charged is None:
                # A person's countdown ends early if the run does, so once it ran out there is no time for another wait.
                waited = remaining if raw_context.person_wait_over else time.monotonic() - started
                charged = max(waited, _MIN_SLICE_SECONDS)
            return charged

        try:
            otp_value = await resolve_otp_value(
                task,
                expected_otp_type=expected_otp_type,
                max_wait_seconds=slice_seconds,
                person_max_wait_seconds=person_seconds,
                ask_person=asks_person,
                poll_started_at=first_poll_started_at,
                created_after=skipped.newer_than if skipped else None,
                rejected_code_hash=skipped.code_hash if skipped else None,
                allowed_credential_parameter_keys=allowed_credential_parameter_keys,
                min_remaining_seconds=state.totp_min_remaining_seconds,
                surface_magic_link=surface_magic_link,
                email_context=email_context,
                raw_context=raw_context,
                webhook_context=webhook_context,
                otp_caller="task_v3",
            )
            if otp_value is None:
                if is_code:
                    return _code_empty(
                        _code_not_yet(
                            state.remaining_budget_seconds - _charged(),
                            sources=_sources_checked(expected_otp_type),
                            earlier_code=_earlier_code(skipped),
                        ),
                        reason=VerificationFailure.NO_CODE_TWICE,
                    )
                return _empty_answer(_NO_LINK_ONCE, _NO_LINK_AVAILABLE, reason=VerificationFailure.NO_LINK_TWICE)
            delivered_row = raw_context.delivered_row
            empty_answer_streak = 0
            # Cleared here, not at delivery: several paths reach a value that is never handed to the
            # model -- a link when a code was asked for, a code when a link was, a link the browser
            # could not open -- and on all of them the run has stopped waiting on the SOURCE.
            state.awaiting_link_since = None
            # A slice that delivered says nothing about why a later request came up empty.
            last_poll_contexts = None
            return otp_value
        except MailboxNeedsReconnect as exc:
            empty_answer_streak = 0
            lost_mailbox = exc.provider
            return _mailbox_lost(
                exc.provider,
                expected_otp_type,
                remaining - _charged(),
                other_inbox_connected=exc.other_inbox_connected,
                waited_for_person=email_context.lost_mailbox_reported,
                skipped=skipped,
            )
        except (NoTOTPVerificationCodeFound, FailedToGetTOTPVerificationCode) as exc:
            lost_mailbox = None
            elapsed = _charged()
            if not is_code and state.polling_spent_seconds + elapsed >= state.budget_seconds:
                return _budget_exhausted(expected_otp_type)
            detail = type(exc).__name__
            if isinstance(exc, FailedToGetTOTPVerificationCode):
                # The webhook was erroring when the slice timed out: an empty answer from a failing
                # source, not a "not yet" from a healthy one.
                if exc.reason:
                    detail = f"{detail}: {exc.reason}"
                if is_code:
                    return _code_empty(
                        _code_source_error(detail, state.remaining_budget_seconds - elapsed),
                        reason=VerificationFailure.SOURCE_ERRORED_TWICE,
                    )
                return _empty_answer(
                    f"the verification source errored ({detail}). Call {_LINK_TOOL} again; do not re-trigger the page.",
                    f"the verification source kept failing ({detail}). Finish the task as failed and say the "
                    "verification step never completed.",
                    reason=VerificationFailure.SOURCE_ERRORED_TWICE,
                )
            empty_answer_streak = 0
            if exc.webhook_diagnostics:
                detail = f"{detail}: {exc.webhook_diagnostics}"
            return _not_yet(
                expected_otp_type, detail, elapsed, webhook_answers=exc.webhook_diagnostics, skipped=skipped
            )
        except Exception as exc:
            LOG.warning(
                "task_v3 verification tool lookup failed",
                task_id=task.task_id,
                tool=_tool_name(expected_otp_type),
                exc_info=True,
            )
            message = f"verification lookup failed: {type(exc).__name__}"
            if is_code:
                return _code_empty(
                    _code_source_error(message, state.remaining_budget_seconds - _charged()),
                    reason=VerificationFailure.LOOKUP_FAILED_TWICE,
                )
            return _empty_answer(
                f"{message}. If the page is waiting on a sign-in link, call open_verification_link again.",
                f"{message} repeatedly. Finish the task as failed and say the verification step never completed.",
                reason=VerificationFailure.LOOKUP_FAILED_TWICE,
            )
        finally:
            state.polling_spent_seconds += _charged()

    def _new_verification_call() -> None:
        state.last_status = None
        state.link_wait_since = None

    async def _get_verification_code(args: dict[str, Any]) -> ToolResult:
        nonlocal cached_otp_value
        _new_verification_call()
        # Per call, not at build time: the active credential can change between calls.
        if not _code_source_can_produce(task, allowed_credential_parameter_keys):
            if _code_credential_not_in_use(task, allowed_credential_parameter_keys):
                return _code_answer(_CODE_CREDENTIAL_NOT_IN_USE)
            return _code_answer(NO_ONE_TIME_CODE_SOURCE)
        cached = cached_otp_value
        if cached is not None:
            if cached.get_otp_type() == OTPType.MAGIC_LINK:
                if not offer_link_tool:
                    return _code_answer(
                        _code_source_error(_SIGN_IN_LINK_INSTEAD_OF_CODE, state.remaining_budget_seconds),
                        arm=VerificationFailure.MAGIC_LINK_UNSUPPORTED_CACHED,
                    )
                # Asked for a code again instead of opening the link: the page may want a code after all, so
                # poll for one rather than repeat the redirect, which would starve a code that arrives later.
                spent_links.add(cached.value)
                cached_otp_value = None
            else:
                cached_otp_value = None
                return _deliver_code(cached)

        polled = await _poll(OTPType.TOTP, skipped=last_code if args.get("new_code") else None)
        if isinstance(polled, ToolResult):
            return polled
        otp_value = polled

        if otp_value.get_otp_type() == OTPType.MAGIC_LINK:
            cached_otp_value = otp_value
            if offer_link_tool:
                _register_link_for_redaction(otp_value.value)
                LOG.info(
                    "task_v3 verification code tool redirected to open_verification_link",
                    task_id=task.task_id,
                    tool="get_verification_code",
                    otp_type=OTPType.MAGIC_LINK.value,
                )
                return ToolResult.error(_MAGIC_LINK_REDIRECT)
            LOG.warning(
                "task_v3 verification source returned a magic link",
                task_id=task.task_id,
                tool="get_verification_code",
                otp_type=OTPType.MAGIC_LINK.value,
            )
            return _code_answer(
                _code_source_error(_SIGN_IN_LINK_INSTEAD_OF_CODE, state.remaining_budget_seconds),
                arm=VerificationFailure.MAGIC_LINK_UNSUPPORTED,
            )
        if otp_value.get_otp_type() != OTPType.TOTP:
            return _code_answer(
                _code_source_error("it returned a value that is not a code", state.remaining_budget_seconds),
                arm=VerificationFailure.VALUE_NOT_A_CODE,
            )
        return _deliver_code(otp_value)

    def _deliver_code(otp_value: OTPValue) -> ToolResult:
        nonlocal last_code
        if bind_credential_codes and otp_value.from_credential_seed:
            # The digits never reach the model. It types the credential's placeholder, and the field write
            # judges that page against the credential's saved sites before it generates the code there.
            placeholder = _credential_totp_placeholder(task, otp_value.credential_parameter_key)
            if placeholder is None:
                return _code_answer(NO_ONE_TIME_CODE_SOURCE)
            # Counted as the digits were: whether the page still needs the code is the agent's verdict.
            state.record_delivery("get_verification_code")
            return ToolResult.ok(
                f"verification_code: {placeholder}\n"
                "Type this placeholder exactly as given; the field receives the one-time code."
            )
        code = otp_value.value
        context = skyvern_context.current()
        if context is not None:
            # Redact the code from this task's artifacts/logs (task-scoped, so bare tasks are covered).
            context.register_secret_value(code)
        state.record_delivery("get_verification_code")
        row = delivered_row
        returned_before = row is not None and last_code is not None and last_code.row_id == row.totp_code_id
        # A credential's own code is always the current one, so there is nothing to skip.
        if asks_person and not otp_value.from_credential_seed:
            now = datetime.utcnow()
            last_code = (
                _ReturnedCode(now, row.totp_code_id, row.created_at + timedelta(microseconds=1), None)
                if row is not None
                else _ReturnedCode(now, None, now, hashlib.sha256(code.encode()).hexdigest())
            )
        placeholder = app.WORKFLOW_CONTEXT_MANAGER.code_for_model(task.workflow_run_id, code)
        if placeholder == code:
            return ToolResult.ok(f"verification_code: {code}", data={CODE_DELIVERED_DATA_KEY: True})
        length = len(skyvern_context.strip_multi_field_totp_code_separators(code))
        answer = (
            f"verification_code: {placeholder}\n"
            f"Type this placeholder exactly as given: the input gets all {length} characters of the code, or only the "
            "ones that `characters` names."
        )
        if row is not None and row.source == TYPED_IN_APP_SOURCE:
            answer += _typed_code_facts(row.created_at, returned_before=returned_before)
        return ToolResult.ok(answer)

    async def _open_verification_link(args: dict[str, Any]) -> ToolResult:
        nonlocal cached_otp_value, first_poll_started_at
        _new_verification_call()
        otp_value: OTPValue | None = cached_otp_value
        if otp_value is None:
            polled = await _poll(OTPType.MAGIC_LINK)
            if isinstance(polled, ToolResult):
                return polled
            otp_value = polled

        if otp_value.get_otp_type() == OTPType.TOTP:
            cached_otp_value = otp_value
            return ToolResult.error(_CODE_INSTEAD_OF_LINK)
        if otp_value.get_otp_type() != OTPType.MAGIC_LINK:
            return _failed(
                _NO_LINK_AVAILABLE, reason=VerificationFailure.VALUE_NOT_A_LINK, tool="open_verification_link"
            )

        url = otp_value.value
        spent_links.add(url)
        # Held only while nothing has been attempted: once a link is handed to the browser or refused,
        # it is treated as spent whatever the outcome, so a retry polls for a fresh one.
        cached_otp_value = otp_value
        _register_link_for_redaction(url)
        page = None
        if page_provider is not None:
            try:
                page = await page_provider()
            except Exception as exc:
                LOG.warning(
                    "task_v3 open_verification_link page unavailable",
                    task_id=task.task_id,
                    error_type=type(exc).__name__,
                )
                page = None
        if page is None:
            return _failed(
                _PAGE_UNAVAILABLE, reason=VerificationFailure.PAGE_UNAVAILABLE, tool="open_verification_link"
            )

        cached_otp_value = None
        # The link is spent on any attempt, so a retry must poll for a newer one. Only affects bare
        # tasks: a workflow run's email poll stays anchored at run start inside resolve_otp_value,
        # where a retry simply returns the newest link after run start.
        first_poll_started_at = datetime.utcnow()
        pre_url = page.url
        navigated = False
        cookies_before = await _cookie_jar(page)
        response_watch = _ResponseWatch(page)
        await refuse_secret_url_on_unverified_host(page, url)
        # The link comes from an email the target site controls, so it clears the same SSRF gate as the
        # step engine's goto, redirect chain included.
        try:
            validated_url = await asyncio.to_thread(validate_fetch_url, url)
            if validated_url != url:
                _register_link_for_redaction(validated_url)
            navigated = True
            response_watch.start()
            began = time.monotonic()
            response = await explain_refused_redirect(
                page.goto(validated_url, timeout=settings.BROWSER_LOADING_TIMEOUT_MS), validate_fetch_url, page
            )
            await revalidate_redirect_chain(response, validate_fetch_url, page.goto)
        except Exception as exc:
            # Both the validator's message and Playwright's embed the target URL, so neither the
            # exception text nor its traceback may be logged.
            LOG.warning(
                "task_v3 open_verification_link navigation failed",
                task_id=task.task_id,
                error_type=type(exc).__name__,
            )
            if navigated:
                await record_task_nav_error_code(task.task_id, exc, validated_url)
            cause = _why_not_opened(exc)
            failure_data: dict[str, Any] | None = None
            if navigated:
                # A sign-in needs a response: one the watch saw, a committed navigation, or a new cookie
                # (Chromium leaves the URL untouched when a cookie landed before goto raised). With none
                # of those the failure arms the finish gate; an unreadable signal fails open to observing.
                cookies_after = await _cookie_jar(page)
                saw_response = response_watch.seen
                session_possible = (
                    saw_response is not False
                    # The browser's own error page is no response.
                    or (page.url != pre_url and not page.url.startswith("chrome-error:"))
                    or cookies_before is None
                    or cookies_after is None
                    or cookies_before != cookies_after
                )
                # The failure leaves the tab on an empty page, or shortly before one, whatever its URL says.
                why_not_back = await _navigate_back(page, pre_url, task.task_id)
                failure_data = {"page_state_changed": True}
                if session_possible:
                    return ToolResult.error(
                        f"the sign-in link did not finish opening: {cause}. It may have signed in before that. "
                        f"{_session_evidence(page, why_not_back, cookies_before, cookies_after)}",
                        data=failure_data,
                    )
            if _is_policy_refusal(exc):
                return _failed(
                    _LINK_REFUSED,
                    reason=VerificationFailure.LINK_REFUSED,
                    tool="open_verification_link",
                    data=failure_data,
                )
            return _failed(
                f"failed to open the sign-in link ({cause}); nothing was signed in. Finish the "
                "task as failed and say the sign-in link could not be opened.",
                reason=VerificationFailure.LINK_OPEN_FAILED if navigated else VerificationFailure.LINK_URL_UNUSABLE,
                tool="open_verification_link",
                data=failure_data,
            )

        finally:
            response_watch.stop()

        status = response.status if response is not None else None
        rejected = status is not None and status >= 400
        returned_to_origin = False
        content = _LINK_OPENED
        if not rejected:
            visible_text = ""
            try:
                visible_text = await page.inner_text("body", timeout=_BODY_TEXT_TIMEOUT_MS)
            except Exception:
                visible_text = ""
            lowered = (visible_text or "").lower()
            signal = next((phrase for phrase in app.AGENT_FUNCTION.MAGIC_LINK_CLOSE_SIGNALS if phrase in lowered), None)
            if signal is not None:
                moved = page.url != pre_url
                returned_to_origin = not moved or await _navigate_back(page, pre_url, task.task_id) is None
                if moved and returned_to_origin and status is not None:
                    content = _moved_back_text(status, visible_text, signal)
            elif await _was_moved_to_refused_address(page, began):
                cookies_after = await _cookie_jar(page)
                why_not_back = await _navigate_back(page, pre_url, task.task_id)
                returned_to_origin = why_not_back is None
                content = (
                    "opened the sign-in link in this tab. Its page then moved on to an address that is not allowed "
                    f"here. {_session_evidence(page, why_not_back, cookies_before, cookies_after)}"
                )
        LOG.info(
            "task_v3 open_verification_link opened",
            task_id=task.task_id,
            tool="open_verification_link",
            status=status,
            returned_to_origin=returned_to_origin,
        )
        if rejected:
            return _failed(
                f"the site rejected the sign-in link (HTTP {status}); it may be expired or already used. "
                "Do not claim to be signed in. If the page offers to send a new link you may request one "
                "and call open_verification_link again; otherwise finish the task as failed.",
                reason=VerificationFailure.LINK_REJECTED_BY_SITE,
                tool="open_verification_link",
                data={"page_state_changed": True},
            )
        state.record_delivery("open_verification_link")
        return ToolResult.ok(content, data={"page_state_changed": True})

    tools: list[ToolSpec] = [
        ToolSpec(
            name="get_verification_code",
            description=(
                "Fetch the one-time / 2FA verification code for this task (from the connected email inbox, "
                "the configured verification webhook, or the saved credential's authenticator). A call waits up "
                "to a couple of minutes for the code and the total wait per task is limited. It returns the "
                "code, or says that no code has arrived yet (with the polling time left), that no code source "
                "is configured, that the polling time is spent, or that the code source returned an error. "
                "Never invent or guess a code." + (_APP_ASKS_FOR_THE_CODE if asks_person else "")
            ),
            parameters={"type": "object", "properties": _NEW_CODE_ARGUMENT if asks_person else {}},
            handler=_get_verification_code,
            billable=False,
        )
    ]
    if offer_link_tool:
        tools.append(
            ToolSpec(
                name="open_verification_link",
                description=(
                    "Fetch the sign-in / magic link the site emailed for this task and open it in the current "
                    "tab. The link is opened backend-side: you will never see the URL, so do not try to read, "
                    "type, or navigate to it yourself. Call this after the page says it sent a sign-in link, then "
                    "observe the page to see what it became. The call waits up to a couple of minutes for the "
                    "link to arrive and the total wait per task is limited, so do not call it before the site has "
                    "sent one."
                ),
                parameters={"type": "object", "properties": {}},
                handler=_open_verification_link,
                billable=False,
                # It calls page.goto() on the live tab, the same class of thing `navigate` does.
                # Not billable (it must not consume the action-step budget) and not recordable (no
                # action row), but a run that opened a link HAS engaged with the page.
                engages_page=True,
            )
        )
    return tools, _GUIDANCE + (_LINK_GUIDANCE if offer_link_tool else "")
