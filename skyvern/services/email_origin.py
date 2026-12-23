"""Work out whether forwarded mail was really signed by the site it claims to come from.

The result is recorded on the inbox row and enforced nowhere yet.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from email import policy
from email.message import Message
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from urllib.parse import urlsplit

import tldextract

from skyvern.utils.email_validation import normalize_email_address

_PSL_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)
_HEADER_END_PATTERN = re.compile(rb"\r?\n\r?\n")
_ARC_RESULTS_PATTERN = re.compile(r"\s*i\s*=\s*(\d{1,3})\s*;\s*([^\s;]+)\s*;(.*)", re.DOTALL)
_DKIM_PASS_PATTERN = re.compile(r"\s*dkim\s*=\s*pass\b", re.IGNORECASE)
_DKIM_DOMAIN_PATTERN = re.compile(r"\bheader\.[id]\s*=\s*(\S+)", re.IGNORECASE)
_GOOGLE_AUTHSERV_ID = "mx.google.com"
_MAX_RECORDED_SIGNERS_LENGTH = 255


@dataclass(frozen=True)
class OriginEvidence:
    """What the receiving server verified, plus the relay's claims, which count only for a trusted relay."""

    signed_from_address: str | None = None
    verified_envelope_sender: str | None = None
    relay_reported_signers: frozenset[str] = frozenset()
    to_covering_signers: frozenset[str] = frozenset()
    to_addresses: frozenset[str] = frozenset()
    unreadable: bool = False


def registrable_domain(value: str) -> str:
    host = value.rsplit("@", 1)[-1].strip().casefold().rstrip(".")
    extracted = _PSL_EXTRACT(host)
    return extracted.top_domain_under_public_suffix or host


def _link_domain(url: str) -> str:
    try:
        return registrable_domain(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def without_bounce_tag(address: str) -> str:
    """A relay group delivers from a per-message bounce address: the group address plus a ``+tag``."""
    local_part, _, domain = normalize_email_address(address).rpartition("@")
    return f"{local_part.rsplit('+', 1)[0]}@{domain}"


def _without_comments_and_quotes(value: str) -> str | None:
    """Drop the parts of an authentication result that can quote sender-chosen text; None when unbalanced."""
    kept: list[str] = []
    depth = 0
    quoted = False
    escaped = False
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\" and (quoted or depth):
            escaped = True
        elif quoted:
            quoted = char != '"'
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif depth:
            continue
        elif char == '"':
            quoted = True
        else:
            kept.append(char)
    return None if quoted or depth else "".join(kept)


def _relay_reported_signers(message: Message) -> frozenset[str]:
    """Read the DKIM passes in the newest ARC set, which must be on top of an unbroken chain.

    A relay that rejects a planted chain may add no set of its own, so enforcing on this needs the ARC seal verified.
    """
    sets: list[tuple[int, str, str]] = []
    for header in message.get_all("ARC-Authentication-Results", []):
        match = _ARC_RESULTS_PATTERN.fullmatch(str(header))
        if match is None:
            return frozenset()
        sets.append((int(match.group(1)), match.group(2), match.group(3)))
    if not sets or [instance for instance, _, _ in sets] != list(range(len(sets), 0, -1)):
        return frozenset()
    _, authserv_id, results = sets[0]
    if authserv_id.casefold() != _GOOGLE_AUTHSERV_ID:
        return frozenset()
    text = _without_comments_and_quotes(results)
    if text is None:
        return frozenset()
    return frozenset(
        registrable_domain(domain.group(1))
        for result in text.split(";")
        if _DKIM_PASS_PATTERN.match(result) and (domain := _DKIM_DOMAIN_PATTERN.search(result))
    )


def _to_covering_signers(message: Message) -> frozenset[str]:
    """Domains whose every signature lists ``To``: which of several signatures passed is not reported."""
    covered: dict[str, bool] = {}
    for header in message.get_all("DKIM-Signature", []):
        tags = {
            name.strip(): "".join(value.split())
            for name, separator, value in (tag.partition("=") for tag in str(header).split(";"))
            if separator
        }
        if tags.get("d"):
            domain = registrable_domain(tags["d"])
            covers_to = "to" in tags.get("h", "").casefold().split(":")
            covered[domain] = covered.get(domain, True) and covers_to
    return frozenset(domain for domain, covers_to in covered.items() if covers_to)


def _only_from_address(message: Message) -> str | None:
    """The author when there is just one: the receiving server does not say which of several it checked."""
    mailboxes = getaddresses([str(value) for value in message.get_all("From", [])])
    return normalize_email_address(mailboxes[0][1]) if len(mailboxes) == 1 else None


def read_origin_evidence(
    raw_mime: bytes, *, dkim_aligned_pass: bool, verified_envelope_sender: str | None
) -> OriginEvidence:
    """``dkim_aligned_pass`` and ``verified_envelope_sender`` must come from the receiving server, not from the mail."""
    header_end = _HEADER_END_PATTERN.search(raw_mime)
    message = BytesHeaderParser(policy=policy.compat32).parsebytes(
        raw_mime[: header_end.start()] if header_end else raw_mime
    )
    return OriginEvidence(
        signed_from_address=_only_from_address(message) if dkim_aligned_pass else None,
        verified_envelope_sender=verified_envelope_sender,
        relay_reported_signers=_relay_reported_signers(message),
        # A signature covers one To header, so a sender can add another without breaking it.
        to_covering_signers=_to_covering_signers(message) if len(message.get_all("To", [])) == 1 else frozenset(),
        to_addresses=frozenset(
            normalize_email_address(address)
            for _, address in getaddresses([str(value) for value in message.get_all("To", [])])
        ),
    )


def check_origin(
    evidence: OriginEvidence,
    *,
    from_address: str,
    author: str,
    forwarding_address: str,
    sender_allowlist: list[str] | None,
    link_urls: list[str],
) -> dict[str, str]:
    """Describe who signed the mail, in values safe to store beside the provider verdicts.

    ``origin_recipient`` matters because a signature alone does not stop a replay: an outsider can
    re-send, unchanged, genuine mail that the site signed and addressed to them.
    """
    expected_recipients = {normalize_email_address(entry) for entry in sender_allowlist or [] if "@" in entry}
    relay = without_bounce_tag(evidence.verified_envelope_sender) if evidence.verified_envelope_sender else None
    relay_trusted = relay in expected_recipients
    expected_recipients.add(normalize_email_address(forwarding_address))

    signers = set(evidence.relay_reported_signers) if relay_trusted else set()
    if from_address and evidence.signed_from_address == normalize_email_address(from_address):
        signers.add(registrable_domain(from_address))

    author_domain = registrable_domain(author)
    if author_domain and author_domain in signers:
        outcome = "pass"
    elif evidence.relay_reported_signers and not relay_trusted:
        outcome = "relay_unlisted" if relay else "relay_unverified"
    else:
        outcome = "mismatch" if signers else "unsigned"

    link_domains = {_link_domain(url) for url in link_urls}
    if not link_domains:
        links = "none"
    elif link_domains <= signers:
        links = "match"
    else:
        links = "partial" if link_domains & signers else "mismatch"

    if outcome != "pass" or author_domain not in evidence.to_covering_signers:
        recipient = "unsigned"
    else:
        recipient = "expected" if evidence.to_addresses & expected_recipients else "other"

    return {
        "origin_check": outcome,
        "origin_author": author_domain[:_MAX_RECORDED_SIGNERS_LENGTH],
        "origin_signers": ",".join(sorted(signers))[:_MAX_RECORDED_SIGNERS_LENGTH],
        "origin_links": links,
        "origin_recipient": recipient,
    }
