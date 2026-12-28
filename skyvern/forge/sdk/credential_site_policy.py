"""Site identity for deciding where a stored credential's secret may be released.

Shared by the interactive credential fill and code-block execution so both doors
apply one policy (SKY-14103)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import tldextract

from skyvern.forge.sdk.browser_action_policy import _DEFAULT_PORTS, BrowserOrigin, canonicalize_origin

# Private PSL entries are included so hosts that hand strangers a subdomain each -- github.io,
# vercel.app, s3.amazonaws.com -- stay separate sites rather than collapsing into one.
_SITE_EXTRACT = tldextract.TLDExtract(include_psl_private_domains=True)

MAX_EXTRA_SITE_URLS = 20
MAX_SITE_URL_LENGTH = 2048


def origin_of(url: str | None) -> BrowserOrigin | None:
    raw = (url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"https://{raw}"
    return canonicalize_origin(raw)


def site_of(url: str | None, extract: tldextract.TLDExtract | None = None) -> tuple[str, int | None, str] | None:
    """A URL's site: scheme and port alongside its domain under the public suffix.

    Scheme and port ride along so a site-wide grant moves between a site's hosts without also
    reaching it over plaintext or on another port, which the origin comparison would refuse.
    """
    origin = origin_of(url)
    if origin is None:
        return None
    extracted = (extract or _SITE_EXTRACT)(origin.host)
    # tldextract renamed this property; read the new name where the installed version has it.
    site = (
        extracted.top_domain_under_public_suffix
        if hasattr(extracted, "top_domain_under_public_suffix")
        else extracted.registered_domain
    )
    return (origin.scheme, origin.port, site) if site else None


def same_site(current_url: str | None, granted_url: str, extract: tldextract.TLDExtract | None = None) -> bool:
    current, granted = site_of(current_url, extract), site_of(granted_url, extract)
    return bool(current and granted and current == granted)


def same_release_scope(current_url: str | None, granted_url: str, extract: tldextract.TLDExtract | None = None) -> bool:
    """Same site, or same origin for hosts without a registrable domain (localhost, bare IPs)."""
    return same_site(current_url, granted_url, extract) or same_origin(current_url, granted_url)


def same_origin(current_url: str | None, granted_url: str) -> bool:
    current, granted = origin_of(current_url), origin_of(granted_url)
    return bool(current and granted and current == granted)


@dataclass(frozen=True)
class LoginSite:
    """A website a login is saved for, covering either its whole site or only its own origin."""

    url: str
    whole_site: bool

    def admits(self, page_url: str | None, extract: tldextract.TLDExtract | None = None) -> bool:
        return same_release_scope(page_url, self.url, extract) if self.whole_site else same_origin(page_url, self.url)


def describe_release_scope(url: str | None, *, whole_site: bool = True) -> str | None:
    """Human-readable name of a URL's release scope, for refusal messages and logs."""
    parts = site_of(url) if whole_site else None
    if parts is not None:
        scheme, port, site = parts
        host = site
    else:
        origin = origin_of(url)
        if origin is None:
            return None
        scheme, port, host = origin.scheme, origin.port, origin.host
    if port is None or _DEFAULT_PORTS.get(scheme) == port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def describe_login_sites(sites: Iterable[LoginSite]) -> str:
    scopes = {describe_release_scope(site.url, whole_site=site.whole_site) or site.url for site in sites}
    return ", ".join(sorted(scopes)) or "no site"
