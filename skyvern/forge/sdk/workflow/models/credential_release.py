"""Refuse releasing a code-block credential secret to a page outside the credential's site (SKY-14103)."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from os import PathLike, fspath
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit, urlunsplit

import structlog
from playwright.async_api import Frame, Page

from skyvern.config import settings
from skyvern.forge.sdk.browser_action_policy import canonicalize_origin
from skyvern.forge.sdk.credential_site_policy import (
    MAX_EXTRA_SITE_URLS,
    LoginSite,
    describe_release_scope,
    origin_of,
    same_release_scope,
)

LOG = structlog.get_logger()

# Mirrors the masking rule in context_manager: substring-matching a short value (a CVV, a
# 2-digit expiry) misfires on unrelated scalars, so short secrets match on equality only.
_SECRET_SUBSTRING_MIN_LENGTH = 5

# Operations that release a caller-supplied text value into the page; the credential release
# guard runs on these before the value leaves the process.
_VALUE_RELEASE_NAMES = frozenset(
    {
        "locator.fill",
        "locator.type",
        "locator.press_sequentially",
        "page.fill",
        "page.type",
        "page.fill_autocomplete",
        "keyboard.type",
        "keyboard.insert_text",
    }
)


def _string_value(value: Any) -> str | None:
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, PathLike):
        return fspath(value)
    return None


def _arg(args: tuple[Any, ...], index: int) -> Any:
    return args[index] if len(args) > index else None


def written_value(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """What the call `name` types into the page, or None for a call that types nothing."""
    if name not in _VALUE_RELEASE_NAMES:
        return None
    return kwargs.get("value", kwargs.get("text", _arg(args, 1 if name.startswith("page.") else 0)))


class _ReleaseTarget(NamedTuple):
    url: str | None
    # Whether the receiving document itself was read; False when ``url`` is only the page it was looked for on.
    observed: bool
    frame: Frame | None = None


async def release_target_url(target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> str | None:
    """The URL of the document that would receive the value: the target element's owner frame."""
    return (await _release_target(target, name, args, kwargs)).url


async def _release_target(target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _ReleaseTarget:
    locator = target
    if name.startswith("page."):
        selector = _string_value(kwargs.get("selector", _arg(args, 0)))
        if not selector:
            # A prompt-only fill (SkyvernPage picks the element itself) names no selector to
            # resolve. The document it will act on is this page, so judge that rather than refuse
            # a fill that may well be on the credential's own site.
            return _ReleaseTarget(_string_value(target.url), observed=False)
        locator = target.locator(selector).first
    # An ElementHandle is already resolved and has no element_handle() of its own.
    if not hasattr(locator, "element_handle"):
        handle = locator
    else:
        # Honour the caller's own timeout: resolving here on a slower budget than the fill that
        # follows would turn a login page that is merely slow into a credential-fill failure.
        timeout = kwargs.get("timeout")
        try:
            handle = await locator.element_handle(
                timeout=timeout if isinstance(timeout, (int, float)) else settings.BROWSER_ACTION_TIMEOUT_MS
            )
        except Exception:
            # The operation may still resolve this element its own way (SkyvernPage retries with
            # AI). Judge the page rather than failing a fill the caller could have recovered.
            owner = target if name.startswith("page.") else getattr(locator, "page", None)
            return _ReleaseTarget(_string_value(getattr(owner, "url", None)), observed=False)
    frame = await handle.owner_frame() if handle is not None else None
    return _ReleaseTarget(None, observed=False) if frame is None else _ReleaseTarget(frame.url, True, frame)


async def _focused_frame_target(page: Page) -> _ReleaseTarget:
    """The document a keystroke lands in, which can be a cross-origin iframe rather than the page. `hasFocus()` is
    also true for every ancestor, so it is the deepest focused frame whose activeElement is not an iframe."""
    try:
        frames = list(page.frames)
    except Exception:
        return _ReleaseTarget(page.url, observed=False)
    focused: Frame | None = None
    unreadable: list[Frame] = []
    for frame in frames:
        try:
            if await frame.evaluate(
                "document.hasFocus() && !['IFRAME', 'FRAME'].includes("
                "(document.activeElement && document.activeElement.tagName) || '')"
            ):
                focused = frame
        except Exception:
            unreadable.append(frame)
            continue
    if focused is not None:
        return _ReleaseTarget(focused.url, True, focused)
    # Nothing claimed focus, which is ordinary when the window is not focused at all, so it cannot
    # refuse by itself. Only a frame we could not read can be hiding focus somewhere off-site; a
    # readable frame already answered, and third-party frames a login page merely embeds are not
    # grounds to refuse a keystroke on the page's own site.
    if any(not same_release_scope(frame.url, page.url) for frame in unreadable):
        return _ReleaseTarget(None, observed=False)
    return _ReleaseTarget(page.url, observed=False)


def saved_site_urls(tested_url: str | None, extra_site_urls: Sequence[str] = ()) -> list[str]:
    """The sites Skyvern holds for a login, tested URL first."""
    return list(dict.fromkeys(url for url in (tested_url, *extra_site_urls) if url))


def login_site_url(raw: str) -> str:
    """An http(s) URL a login can be saved for, without query or fragment; raises ValueError otherwise."""
    url = raw.strip()
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.password is not None
        or describe_release_scope(url) is None
    ):
        raise ValueError("Not a website URL a login can be saved for")
    return urlunsplit(parts._replace(query="", fragment=""))


def normalize_extra_site_urls(tested_url: str | None, urls: Iterable[str]) -> list[str]:
    """One login site URL per site, leaving out the tested URL's site; raises ValueError otherwise."""
    kept: list[str] = []
    for raw in urls:
        if not tested_url:
            raise ValueError("Save the login's tested URL before adding more sites")
        url = login_site_url(raw)
        if any(same_release_scope(url, other) for other in saved_site_urls(tested_url, kept)):
            continue
        if len(kept) == MAX_EXTRA_SITE_URLS:
            raise ValueError(f"A login can sign in on at most {MAX_EXTRA_SITE_URLS} extra sites")
        kept.append(url)
    return kept


def login_release_sites(
    tested_url: str | None, vault_sites: Sequence[LoginSite] | None, extra_site_urls: Sequence[str] = ()
) -> list[LoginSite] | None:
    """Where a login's secrets may go: its vault item's readable sites, else the whole site of each URL it is saved
    for. The item's sites come first because a tested URL saved later covers its whole site; None means unconfined."""
    if vault_sites is not None:
        return [site for site in vault_sites if describe_release_scope(site.url.strip()) is not None]
    sites = [
        LoginSite(url.strip(), whole_site=True)
        for url in saved_site_urls(tested_url, extra_site_urls)
        if describe_release_scope(url.strip()) is not None
    ]
    return sites or None


def redact_secrets(text: str | None, labels: Iterable[tuple[str, str]]) -> str | None:
    """``text`` with each (secret, label) secret replaced by its label in one pass, longest first and ignoring case,
    since a refused URL's host is lowercased. No length floor: over-redacting a short secret only garbles refusal
    text, while a floor would let a short secret such as a PIN through."""
    if text is None:
        return None
    by_secret: dict[str, str] = {}
    for secret, label in labels:
        if secret:
            by_secret.setdefault(secret.casefold(), label)
    if not by_secret:
        return text
    pattern = re.compile("|".join(re.escape(secret) for secret in sorted(by_secret, key=len, reverse=True)), re.I)
    return pattern.sub(lambda match: by_secret.get(match.group(0).casefold(), "[redacted]"), text)


def describe_refused_target(url: str | None, labels: Iterable[tuple[str, str]]) -> tuple[str | None, str | None]:
    """(site, host) of a refused target with its secrets redacted. Redacted before parsing too, since reducing a URL
    to its site cuts a secret holding `.` or `/` into fragments the full-secret match no longer finds."""
    labels = [(secret, label) for secret, label in labels if secret]
    # Hostname-safe stand-ins keep the redacted URL parseable; the real labels go in after parsing.
    tokens = [(secret, f"redacted{index}x") for index, (secret, _) in enumerate(labels)]
    restore = [(token, label) for (_, token), (_, label) in zip(tokens, labels, strict=True)]
    redacted_url = redact_secrets(url, tokens)
    origin = origin_of(redacted_url)
    scope = describe_release_scope(redacted_url)
    host = origin.host if origin is not None else None
    return (
        redact_secrets(redact_secrets(scope, restore), labels),
        redact_secrets(redact_secrets(host, restore), labels),
    )


class CodeBlockCredentialReleaseError(Exception):
    # Duck-typed marker consumed by the secure runner's transport map (same convention as
    # RecordingLocator._skyvern_brokerable_handle): a refusal must cross the protocol as a
    # denied operation, not a healable browser failure.
    skyvern_denied_page_operation = True


@dataclass(frozen=True)
class CredentialReleaseRefusal:
    parameter_key: str
    # None when the guard did not read the receiving document, or when its origin holds a secret.
    origin: str | None
    outcome: Literal["credential_off_site", "credential_without_site"]


@dataclass(frozen=True)
class ArmedSecret:
    secret_value: str
    allowed_url: str
    parameter_key: str
    # An unenforced secret is only logged when it would have been refused.
    enforced: bool = True
    whole_site: bool = True

    def admits(self, target_url: str | None) -> bool:
        return LoginSite(self.allowed_url, self.whole_site).admits(target_url)

    @property
    def allowed_scope(self) -> str | None:
        return describe_release_scope(self.allowed_url, whole_site=self.whole_site)


class CredentialReleaseGuard:
    def __init__(self, *, workflow_run_id: str | None = None, block_label: str | None = None) -> None:
        self._armed: list[ArmedSecret] = []
        self._workflow_run_id = workflow_run_id
        self._block_label = block_label
        # Set only on a confined run's guard, by `hold_typed_literals`.
        self._typed_literals: set[str] | None = None
        self._code_sources: list[tuple[Callable[[], Iterable[str]], tuple[ArmedSecret, ...]]] = []
        self._refusals: deque[tuple[CodeBlockCredentialReleaseError, CredentialReleaseRefusal]] = deque(maxlen=8)

    @property
    def workflow_run_id(self) -> str | None:
        return self._workflow_run_id

    @property
    def confined(self) -> bool:
        return self._typed_literals is not None

    def hold_typed_literals(self, values: Iterable[object]) -> None:
        """Make this a confined run's guard: these armed values, and the codes of `hold_codes`, are judged in every
        written value, whether a placeholder resolved them or the model typed them."""
        if self._typed_literals is None:
            self._typed_literals = set()
        self._typed_literals.update(value for value in values if isinstance(value, str) and value)

    def hold_codes(self, parameter_key: str, live_codes: Callable[[], Iterable[str]]) -> None:
        """On a confined run, judge each code that ``live_codes`` returns at a write like a secret of the credential
        ``parameter_key``. Made from its seed, they are the same in every block's guard, also after a restart."""
        if self._typed_literals is None:
            return
        owners = {
            (entry.allowed_url, entry.whole_site, entry.enforced): entry
            for entry in self._armed
            if entry.parameter_key == parameter_key
        }
        if owners:
            self._code_sources.append((live_codes, tuple(owners.values())))

    def literal_matches(self, value: object) -> list[ArmedSecret]:
        """The held values that a written value contains, at any length: a copied short password cannot be told
        from a coincidence, so off-site text that merely contains one is refused too."""
        if self._typed_literals is None or not isinstance(value, str) or not value:
            return []
        found = [
            entry for entry in self._armed if entry.secret_value in self._typed_literals and entry.secret_value in value
        ]
        for live_codes, owners in self._code_sources:
            for code in live_codes():
                if code and code in value:
                    found.extend(replace(owner, secret_value=code) for owner in owners)
        return found

    def arm(
        self,
        secret_value: object,
        allowed_url: object,
        parameter_key: str,
        *,
        enforced: bool = True,
        whole_site: bool = True,
    ) -> bool:
        """Arm one secret, or report that its saved login site yields no scope to compare against."""
        if not (isinstance(secret_value, str) and secret_value and isinstance(allowed_url, str)):
            return False
        scoped = allowed_url.strip()
        if not scoped or describe_release_scope(scoped) is None:
            return False
        self._armed.append(ArmedSecret(secret_value, scoped, parameter_key, enforced, whole_site))
        return True

    def arm_siteless(self, secret_value: object, parameter_key: str, *, enforced: bool = True) -> bool:
        """Arm a secret whose login is saved for no website a scope can be read from, refusing it everywhere."""
        if not (isinstance(secret_value, str) and secret_value):
            return False
        self._armed.append(ArmedSecret(secret_value, "", parameter_key, enforced))
        return True

    def arm_login(
        self,
        secret_values: Iterable[object],
        parameter_key: str,
        *,
        tested_url: str | None,
        vault_sites: Sequence[LoginSite] | None,
        enforce_vault_sites: bool,
        extra_site_urls: Sequence[str] = (),
    ) -> list[ArmedSecret]:
        """Arm a login's secrets against its vault item's saved sites, else its saved URLs; returns what was armed.
        Unenforced vault sites yield to an enforced saved URL, so only an untested login is armed log-only."""
        start = len(self._armed)
        saved = saved_site_urls(tested_url, extra_site_urls)
        use_vault_sites = vault_sites is not None and (enforce_vault_sites or not saved)
        sites = login_release_sites(tested_url, vault_sites if use_vault_sites else None, extra_site_urls)
        if sites is None:
            return []
        enforced = enforce_vault_sites if use_vault_sites else True
        for secret in secret_values:
            armed = False
            for site in sites:
                armed |= self.arm(secret, site.url, parameter_key, enforced=enforced, whole_site=site.whole_site)
            if not armed:
                self.arm_siteless(secret, parameter_key, enforced=enforced)
        return self._armed[start:]

    @property
    def is_armed(self) -> bool:
        return bool(self._armed)

    def log_armed(self) -> None:
        enforced = [entry for entry in self._armed if entry.enforced]
        scopes = sorted({entry.allowed_scope or "unreadable" for entry in enforced})
        LOG.info(
            "codeblock_credential_release_armed",
            parameter_keys=sorted({entry.parameter_key for entry in enforced}),
            observed_parameter_keys=sorted({entry.parameter_key for entry in self._armed if not entry.enforced}),
            allowed_scopes=scopes,
            secret_count=len(enforced),
            workflow_run_id=self._workflow_run_id,
            block_label=self._block_label,
        )

    def match(self, value: object) -> ArmedSecret | None:
        matches = self.matches(value)
        return matches[0] if matches else None

    def matches_anywhere(self, value: object) -> list[ArmedSecret]:
        """Every armed secret appearing anywhere in ``value``, ignoring the short-secret length
        floor ``matches`` applies. For a channel with no release target, where refusal is the only
        outcome, a false refusal is a visible authoring error but a missed short secret -- a CVV or
        a 2-digit expiry embedded in a longer answer -- is a silent release."""
        if not isinstance(value, str) or not value:
            return []
        return [entry for entry in self._armed if entry.secret_value in value]

    def matches(self, value: object) -> list[ArmedSecret]:
        if not isinstance(value, str) or not value:
            return []
        found: list[ArmedSecret] = []
        for entry in self._armed:
            if len(entry.secret_value) >= _SECRET_SUBSTRING_MIN_LENGTH:
                if entry.secret_value in value:
                    found.append(entry)
            elif value == entry.secret_value:
                found.append(entry)
        return found

    async def enforce(self, target: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        """Refuse `name` before it runs if it would release an armed secret off-site; `target` is
        the receiving locator for locator.* names and the page for page.* / keyboard.* names."""
        if name not in _VALUE_RELEASE_NAMES:
            return
        candidates = self.matches(written_value(name, args, kwargs))
        if not candidates:
            return
        if name.startswith("keyboard."):
            receiver = await _focused_frame_target(target)
        else:
            receiver = await _release_target(target, name, args, kwargs)
        refused = self._refused_owner(candidates, receiver.url)
        if refused is None:
            return
        error = self._refusal_error(refused, receiver.url, operation=name)
        refusal = CredentialReleaseRefusal(
            refused.parameter_key,
            self._observed_origin(receiver),
            "credential_off_site" if refused.allowed_scope else "credential_without_site",
        )
        self._refusals.append((error, refusal))
        raise error

    def refusal_for(self, exception: BaseException) -> CredentialReleaseRefusal | None:
        """What `enforce` saw when it raised exactly ``exception``. Matched by identity, because authored code can
        build an equal-looking exception."""
        return next((refusal for error, refusal in self._refusals if error is exception), None)

    def _observed_origin(self, receiver: _ReleaseTarget) -> str | None:
        if not receiver.observed:
            return None
        origin = canonicalize_origin(receiver.url)
        # Compared before parsing too: a secret holding `.` or `/` no longer matches once the URL is cut to its origin.
        without_secrets = redact_secrets(receiver.url, [(entry.secret_value, "") for entry in self._armed])
        return origin.canonical if origin is not None and canonicalize_origin(without_secrets) == origin else None

    def refused_release(self, value: object, target_url: str | None) -> ArmedSecret | None:
        """The armed secret inside *value* that *target_url* may not receive, if any.

        Matching keeps the short-secret length floor: this channel has a release target, so a
        two-digit expiry appearing inside an unrelated number would refuse an ordinary request.
        """
        return self._refused_owner(self.matches(value), target_url)

    def _refused_owner(self, candidates: list[ArmedSecret], target_url: str | None) -> ArmedSecret | None:
        # Two credentials can legitimately hold the SAME value (one username saved against two
        # sites), and either owner may authorize it. A shorter secret merely appearing inside the
        # value being filled is a different secret, though, and cannot authorize releasing the
        # longer one: site A's "hunter2!" must not ride out on site B's "hunter2".
        for secret_value in dict.fromkeys(candidate.secret_value for candidate in candidates):
            owners = [candidate for candidate in candidates if candidate.secret_value == secret_value]
            # An unenforced owner decides only when no enforced one holds the value.
            deciding = [owner for owner in owners if owner.enforced] or owners
            if any(owner.admits(target_url) for owner in deciding):
                continue
            if deciding[0].enforced:
                return deciding[0]
            self._log_would_refuse(deciding[0], target_url)
        return None

    def _labels(self) -> list[tuple[str, str]]:
        return [(entry.secret_value, entry.parameter_key) for entry in self._armed]

    def _redact(self, text: str | None) -> str | None:
        return redact_secrets(text, self._labels())

    def _log_would_refuse(self, entry: ArmedSecret, target_url: str | None) -> None:
        actual_scope, actual_host = describe_refused_target(target_url, self._labels())
        LOG.info(
            "codeblock_credential_release_would_refuse",
            parameter_key=entry.parameter_key,
            allowed_scope=self._redact(entry.allowed_scope),
            actual_scope=actual_scope,
            actual_host=actual_host,
            workflow_run_id=self._workflow_run_id,
            block_label=self._block_label,
        )

    def check_release(
        self,
        entry: ArmedSecret,
        target_url: str | None,
        *,
        operation: str,
        alternatives: list[ArmedSecret] | None = None,
    ) -> None:
        refused = self._refused_owner([entry, *(alternatives or [])], target_url)
        if refused is not None:
            raise self._refusal_error(refused, target_url, operation=operation)

    def _refusal_error(
        self, entry: ArmedSecret, target_url: str | None, *, operation: str
    ) -> CodeBlockCredentialReleaseError:
        # Never fall back to the stored URL itself: it can carry basic-auth credentials or a
        # token in its query, and this string reaches both the logs and the run record.
        allowed_scope = self._redact(entry.allowed_scope) or "no website Skyvern can check"
        actual_scope, actual_host = describe_refused_target(target_url, self._labels())
        actual_scope = actual_scope or "a page whose site could not be identified"
        LOG.warning(
            "codeblock_credential_release_refused",
            parameter_key=entry.parameter_key,
            allowed_scope=allowed_scope,
            actual_scope=actual_scope,
            # The host is the actionable fact for a repair; the message stays at site granularity.
            actual_host=actual_host,
            operation=operation,
            workflow_run_id=self._workflow_run_id,
            block_label=self._block_label,
        )
        next_step = (
            "Continue the sign-in on the credential's own site instead."
            if entry.allowed_scope
            else "Give the login a website with a Base domain, Host or Default URI match."
        )
        return CodeBlockCredentialReleaseError(
            f"Refused to type the saved credential `{entry.parameter_key}` here: the credential "
            f"belongs to {allowed_scope}, but this field is on {actual_scope}. {next_step}"
        )
