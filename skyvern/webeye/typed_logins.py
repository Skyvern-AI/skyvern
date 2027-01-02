from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qsl, unquote, urlsplit

import structlog
import tldextract
from playwright.async_api import ElementHandle, Frame, Locator, Page
from pyotp import TOTP

from skyvern.forge import app
from skyvern.forge.sdk.browser_action_policy import BrowserOrigin
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext, current
from skyvern.forge.sdk.credential_site_policy import LoginSite, origin_of
from skyvern.forge.sdk.services.credentials import live_totp_codes, parse_totp_config
from skyvern.forge.sdk.workflow.models.credential_release import (
    _SECRET_SUBSTRING_MIN_LENGTH,
    CodeBlockCredentialReleaseError,
    _release_target,
    saved_site_urls,
)
from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.redacted_screen_mask import cover_typed_redacted_values, focused_address

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext

LOG = structlog.get_logger()
# The shared list downloads at its first use, and typing must never wait for a download.
_SITES = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True, cache_dir=None)
_SIGN_IN_QUERY_NAMES = {"samlrequest", "relaystate", "wtrealm", "wctx", "client_id", "redirect_uri", "response_type"}
_SIGN_IN_PATH_PARTS = {"saml", "saml2", "oauth", "oauth2", "openid", "openid-connect", "adfs", "idp", "sso", "cas"}
_NO_ADDRESS_OF_ITS_OWN = ("", "about:blank", "about:srcdoc")


class SiteResult(StrEnum):
    """In order of precedence: several logins can hold the same value, and the best result counts."""

    SAME_SITE = "same_site"
    SAME_SITE_OTHER_HOST = "same_site_other_host"
    SIGN_IN_PROVIDER = "sign_in_provider"
    ANOTHER_SITE_BLOCK_START = "another_site_block_start"
    ANOTHER_SITE_SIGN_IN_REQUEST = "another_site_sign_in_request"
    ANOTHER_SITE_FROM_SAVED_SITE = "another_site_from_saved_site"
    ANOTHER_SITE = "another_site"
    NO_PAGE_SITE = "no_page_site"
    NO_SAVED_SITE = "no_saved_site"


@dataclass
class TypingBlock:
    task_id: str
    block_type: str | None
    start_url: str | None
    scripted: bool = False
    # The block's own address, unless a model wrote it.
    given_url: str | None = None
    label: str | None = None
    logged: set[int] = field(default_factory=set)


def begin_block(
    context: SkyvernContext,
    task_id: str,
    block_type: str | None,
    start_url: str | None,
    *,
    scripted: bool = False,
    given_url: str | None = None,
    label: str | None = None,
) -> None:
    if not context.typing_block or context.typing_block.task_id != task_id:
        # Task V2 plans its blocks itself, so their addresses are a model's.
        given_url = None if context.task_v2_id else given_url
        context.typing_block = TypingBlock(task_id, block_type, start_url, given_url=given_url, label=label)
    context.typing_block.scripted = scripted


def _site(origin: BrowserOrigin) -> str:
    return _SITES(origin.host).top_domain_under_public_suffix or origin.host


def _saved_sites(run: WorkflowRunContext, key: str) -> list[BrowserOrigin]:
    urls = saved_site_urls(run.credential_tested_urls.get(key), run.credential_extra_site_urls.get(key, ()))
    urls.extend(site.url for site in run.bitwarden_login_sites.get(key, ()))
    return [origin for url in urls if (origin := origin_of(url))]


def _rule(run: WorkflowRunContext, key: str, vault_first: bool) -> tuple[list[LoginSite], bool] | None:
    """Return the sites the guard compares and whether it enforces them, or None if it compares none."""
    urls = saved_site_urls(run.credential_tested_urls.get(key), run.credential_extra_site_urls.get(key, ()))
    vault = run.bitwarden_login_sites.get(key)
    if vault is not None and (vault_first or not urls):
        return list(vault), vault_first
    sites = [LoginSite(url.strip(), whole_site=True) for url in urls if origin_of(url)]
    return (sites, True) if sites else None


def _admitted(
    run: WorkflowRunContext, matches: dict[str, dict[str, str]], url: str, *, vault_first: bool
) -> bool | None:
    """Return the guard's answer for the typed text, or None if it compares no matching login."""
    answers = []
    for owners in matches.values():
        rules = [rule for key in owners if (rule := _rule(run, key, vault_first))]
        if rules:
            deciding = [sites for sites, enforced in rules if enforced] or [sites for sites, _ in rules]
            answers.append(any(site.admits(url, _SITES) for sites in deciding for site in sites))
    return all(answers) if answers else None


def _classify(saved: list[BrowserOrigin], page: BrowserOrigin | None, url: str, start: str | None) -> SiteResult:
    if not saved or not page:
        return SiteResult.NO_PAGE_SITE if saved else SiteResult.NO_SAVED_SITE
    sites = {origin.host: _site(origin) for origin in saved}
    site = _site(page)
    if site in sites.values():
        return SiteResult.SAME_SITE if page.host in sites else SiteResult.SAME_SITE_OTHER_HOST
    if app.AGENT_FUNCTION.is_sign_in_provider_host(page.host):
        return SiteResult.SIGN_IN_PROVIDER
    if site == start:
        return SiteResult.ANOTHER_SITE_BLOCK_START
    parts = urlsplit(url)
    decoded = unquote(parts.query + "#" + parts.fragment).lower()
    names = {name.lower() for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
    paths = set(parts.path.lower().split("/"))
    if names & _SIGN_IN_QUERY_NAMES or paths & _SIGN_IN_PATH_PARTS or any(host in decoded for host in sites):
        return SiteResult.ANOTHER_SITE_SIGN_IN_REQUEST
    return SiteResult.ANOTHER_SITE_FROM_SAVED_SITE if start in sites.values() else SiteResult.ANOTHER_SITE


def _totp_config(run: WorkflowRunContext, login: dict[str, object]) -> TOTP | None:
    ref = login.get("totp")
    seed = run.secrets.get(run.totp_secret_value_key(ref)) if isinstance(ref, str) else None
    return parse_totp_config(seed) if isinstance(seed, str) else None


def _mask_host(host: str, secrets: list[str]) -> str:
    # The log masks secrets as saved, but host names are lower case.
    for secret in secrets:
        host = host.replace(secret, "*")
    return host


def _matches(run: WorkflowRunContext, text: str) -> dict[str, dict[str, str]]:
    matches: dict[str, dict[str, str]] = defaultdict(dict)
    has_six_digits = re.search(r"\d{6}", text) is not None
    for key, login in run.values.items():
        if not isinstance(login, dict):
            continue
        for name in ("username", "password"):
            raw = run.secrets.get(ref) if isinstance(ref := login.get(name), str) else None
            if isinstance(raw, str) and (text == raw or len(raw) >= _SECRET_SUBSTRING_MIN_LENGTH and raw in text):
                matches[raw].setdefault(key, name)
        if has_six_digits and (config := _totp_config(run, login)):
            for code in live_totp_codes(config, now=time.time()):
                if code in text:
                    matches[code].setdefault(key, "code")
    return matches


def _document_url(realm: Page | Frame) -> str:
    while realm.url in _NO_ADDRESS_OF_ITS_OWN and (parent := getattr(realm, "parent_frame", None)):
        realm = parent
    return realm.url.removeprefix("blob:")


def _web_origin(url: str) -> BrowserOrigin | None:
    return origin_of(url) if url.lower().startswith(("https://", "http://")) else None


def record_typed_login(realm: Page | Frame, text: str) -> None:
    with contained_effect("typed login record"):
        ctx = current()
        if not ctx or not ctx.workflow_run_id or not (block := ctx.typing_block):
            return
        run = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(ctx.workflow_run_id)
        if not text or not run or not (matches := _matches(run, text)):
            return

        within_saved = _admitted(run, matches, realm.url, vault_first=False)
        within_vault = _admitted(run, matches, realm.url, vault_first=True)
        keys = {key for owners in matches.values() for key in owners}
        sites = {key: _saved_sites(run, key) for key in keys}

        url = _document_url(realm)
        page = _web_origin(url)
        start = _site(origin) if (origin := origin_of(block.start_url)) else None
        host = page.host if page else None
        results = {key: _classify(saved, page, url, start) for key, saved in sites.items()}
        precedence = list(SiteResult).index
        for value, owners in matches.items():
            if any(value != other and value in other for other in matches):
                continue
            key = min(owners, key=lambda k: precedence(results[k]))
            result = results[key]
            identity = hash((key, owners[key], result, within_saved, within_vault, host))
            if identity in block.logged:
                continue
            block.logged.add(identity)

            hidden = {v for v in run.secrets.values() if isinstance(v, str) and v}
            for login in run.values.values():
                if isinstance(login, dict) and (config := _totp_config(run, login)):
                    hidden.add(config.secret.rstrip("="))
            secrets = sorted({v.lower() for v in hidden | matches.keys() if v}, key=len, reverse=True)
            LOG.info(
                "saved_login_typed",
                site_result=result,
                login_field=owners[key],
                within_saved_sites=within_saved,
                within_vault_sites=within_vault,
                page_host=_mask_host(host, secrets) if host else None,
                saved_hosts=sorted({_mask_host(origin.host, secrets) for origin in sites[key]}),
                block_type=block.block_type,
                engine="script" if block.scripted else ctx.engine,
                credential_id=run.get_resolved_credential_parameter_id(key),
                organization_id=ctx.organization_id or run.organization_id,
                workflow_run_id=ctx.workflow_run_id,
            )


async def _receiving_url(realm: Page | Frame, target: str | Locator | ElementHandle | None) -> str | None:
    """The address of the document that gets the text, or None if the focus is in a frame that cannot be named. The
    frame of a field is found as the guard of the saved logins finds it."""
    if target is None:
        return await focused_address(cast(Page, realm))
    if isinstance(target, str):
        receiver = await _release_target(realm, "page.fill", (target,), {})
    else:
        receiver = await _release_target(target, "locator.fill", (), {})
    return _document_url(receiver.frame or realm)


def _customer_url(context: SkyvernContext, block: TypingBlock) -> str | None:
    """The block's address if the customer gave it. A task outside of a workflow comes with its address."""
    if not block.given_url or not context.workflow_run_id:
        return block.given_url
    run = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(context.workflow_run_id)
    return block.given_url if run and run.customer_gave_address(block.label) else None


async def check_new_account_password_site(
    realm: Page | Frame | None, target: str | Locator | ElementHandle | None, text: str, *, typed: bool = False
) -> None:
    """Raise if ``text`` holds a password that v3 made for an account on another site. Its site is the one where it
    is ``typed`` first; the address that the customer gave the block is allowed too."""
    context = current()
    # A customer's own code types without a block, and what it types is up to the customer.
    if context is None or (block := context.typing_block) is None:
        return
    made = [name for name, password in context.new_account_passwords.items() if password in text]
    if not made:
        return
    url = await _receiving_url(realm if realm is not None else cast(Locator, target).page, target)
    if url is None:
        raise CodeBlockCredentialReleaseError(
            f"Refused to type `{made[0]}` here: it can't be told which frame has the focus. Click the field, then "
            "type it again."
        )
    origin = _web_origin(url)
    for name in made:
        own = context.new_account_password_sites.get(name)
        if own is None:
            if typed and origin:
                context.new_account_password_sites[name] = origin.canonical
            continue
        allowed = [site for site in (own, _customer_url(context, block)) if site]
        if not any(LoginSite(site, whole_site=True).admits(url, _SITES) for site in allowed):
            raise CodeBlockCredentialReleaseError(
                f"Refused to type `{name}` here: this password was first typed on {own}, and this field is on "
                f"{origin.canonical if origin else 'a page without a web address'}. To type it on another site, the "
                "workflow needs a Task V3 block that explicitly starts there."
            )


async def before_typing(realm: Page | Frame | None, target: str | Locator | ElementHandle | None, text: str) -> None:
    await check_new_account_password_site(realm, target, text, typed=True)
    with contained_effect("typed login record"):
        record_typed_login(realm if realm is not None else cast(Locator, target).page, text)
    await cover_typed_redacted_values(realm, target, text)
