import base64
import bisect
import contextvars
import dataclasses
import functools
import heapq
import html
import itertools
import json
import re
import urllib.parse
from array import array
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from typing import Any

import structlog

from skyvern.forge.sdk.core import skyvern_context
from skyvern.utils.raw_secret_redaction import (
    TEXT_BUILDER_SLICE_CHARS,
    TWIN_PREFIXES,
    TWIN_SUFFIXES,
    TextBuilder,
    artifact_scan_text,
    check_scan_budget,
    has_credential_shape,
    is_hex_credential,
    is_password_input_name,
    is_private_key_block,
    iter_artifact_credential_spans,
    iter_auth_scheme_credentials,
    iter_jwt_runs,
    percent_decoded,
    scan_budget,
)
from skyvern.utils.strings import page_tree_forms

LOG = structlog.get_logger()

REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"
# As long as the placeholder, with the letters and digits of a credential.
_WORD_LIKE_PLACEHOLDER = ("x0" * len(REDACTED_SECRET_PLACEHOLDER))[: len(REDACTED_SECRET_PLACEHOLDER)]
# Stands for one character of a secret in a text that keeps its length. Unicode reserves it for internal use.
SECRET_MASK = "\ufdd0"
# Brackets are not valid in a URL path, and path matchers built on `[A-Za-z0-9_.-]+` must still match a scrubbed one.
_PATH_SEGMENT_PLACEHOLDER = REDACTED_SECRET_PLACEHOLDER.strip("[]")
_PATH_PLACEHOLDER_RE = re.compile(re.escape(_PATH_SEGMENT_PLACEHOLDER) + r"(?:_[0-9]+)?")
# Stored in place of an artifact whose redaction failed. A JSON string, so JSON readers still parse it.
REDACTION_FAILED_STUB = b'"[REDACTED_SECRET] artifact withheld: secret redaction failed"'
MIN_SECRET_LENGTH = 4
MIN_NUMERIC_SECRET_LENGTH = 6
# Shorter variants only match on token boundaries, so they cannot redact inside an unrelated word.
MIN_UNANCHORED_SECRET_LENGTH = 8

# Names whose value is scrubbed out of a stored artifact, irreversibly. Distinct from the `***`
# mask in utils/secret_headers.py, which is a reversible API round-trip placeholder for every
# header a customer authored, so the two cannot be merged.
SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)
SENSITIVE_HEADER_NAME_ENDINGS: tuple[str, ...] = (
    "auth",
    "authentication",
    "code-verifier",
    "key",
    "mfa-code",
    "otp",
    "passcode",
    "passphrase",
    "passwd",
    "password",
    "pwd",
    "secret",
    "sessid",
    "session",
    "session-id",
    "token",
)
SENSITIVE_QUERY_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "auth",
        "otp",
        "totp",
        "mfa_code",
        "session",
        "session_id",
        "sessionid",
        "client_secret",
        "auth_token",
        "oauth_token",
        "code_verifier",
        "samlresponse",
    }
)
SENSITIVE_FORM_FIELD_NAMES: frozenset[str] = SENSITIVE_QUERY_PARAM_NAMES | frozenset(
    {
        "pass",
        "pw",
        "psw",
        "pswd",
        "j_password",
        "cvv",
        "cvc",
        "cvv2",
        "cvc2",
        "security_code",
        "card_cvv",
        "cardcode",
        "card_number",
        "cardnumber",
        "card_no",
        "account_number",
        "ssn",
        "pin",
    }
)


def _normalized_name(name: str) -> str:
    return name.lower().replace("_", "").replace("-", "")


# Names compare without case, `_` or `-`, so `accessToken` and `access-token` match `access_token`.
_NORMALIZED_HEADER_NAME_ENDINGS = tuple(
    _normalized_name(name) for name in (*SENSITIVE_HEADER_NAMES, *SENSITIVE_HEADER_NAME_ENDINGS)
)
_NORMALIZED_QUERY_PARAM_NAMES = frozenset(_normalized_name(name) for name in SENSITIVE_QUERY_PARAM_NAMES)
_NORMALIZED_FORM_FIELD_NAMES = frozenset(_normalized_name(name) for name in SENSITIVE_FORM_FIELD_NAMES)
_URL_HEADER_NAMES = frozenset({"referer", "location", "contentlocation", ":path"})
# The last word of a header name whose number is a size, a time or a limit, such as `Access-Control-Max-Age`.
_SIZE_HEADER_LAST_WORDS = frozenset(
    {"length", "size", "age", "after", "time", "duration", "limit", "remaining", "reset"}
)
_NAME_PART_SEPARATOR_RE = re.compile(r"[\[\]$:.]+")
# A twin of a listed name keeps the listed name as its exact residue once TWIN_PREFIXES, TWIN_SUFFIXES and trailing
# digits come off; nothing else may sit in the name.
_DIGITS = frozenset("0123456789")
# No form field name is this long; a longer one is checked for exact membership only, which keeps the twin check cheap.
_MAX_TWIN_NAME_CHARS = 256


def _leaf_name(name: str) -> str:
    """The field a structured name ends in: the last non-empty part after `[`, `]`, `$`, `:` or `.`
    (`user[password]`, `a[b][token]`, `ctl00$Password`, `form1:password`, `login.password`)."""
    parts = [part for part in _NAME_PART_SEPARATOR_RE.split(name) if part]
    return parts[-1] if parts else name


@functools.lru_cache(maxsize=8)
def _name_lengths(normalized_names: frozenset[str]) -> tuple[int, ...]:
    return tuple(sorted({len(name) for name in normalized_names}))


@functools.lru_cache(maxsize=4096)
def _is_listed_or_twin(normalized: str, normalized_names: frozenset[str]) -> bool:
    """Collects the positions reachable by stripping modifier words from the front and from the back, then looks for
    a listed name between two such positions. Linear in the name, with no regex to backtrack."""
    if normalized in normalized_names:
        return True
    size = len(normalized)
    if size > _MAX_TWIN_NAME_CHARS or not any(name in normalized for name in normalized_names):
        return False
    starts = {0}
    pending = [0]
    while pending:
        index = pending.pop()
        for word in TWIN_PREFIXES:
            if normalized.startswith(word, index) and index + len(word) not in starts:
                starts.add(index + len(word))
                pending.append(index + len(word))
    ends = {size}
    pending = [size]
    while pending:
        index = pending.pop()
        candidates = [index - len(word) for word in TWIN_SUFFIXES if normalized.endswith(word, 0, index)]
        if index and normalized[index - 1] in _DIGITS:
            candidates.append(index - 1)
        for candidate in candidates:
            if candidate not in ends:
                ends.add(candidate)
                pending.append(candidate)
    lengths = _name_lengths(normalized_names)
    return any(
        start + length in ends and normalized[start : start + length] in normalized_names
        for start in starts
        for length in lengths
    )


def _is_sensitive_name(name: str, normalized_names: frozenset[str]) -> bool:
    decoded = percent_decoded(name)
    leaf = _leaf_name(decoded)
    return (
        _is_listed_or_twin(_normalized_name(decoded), normalized_names)
        or _is_listed_or_twin(_normalized_name(leaf), normalized_names)
        or (len(leaf) <= _MAX_TWIN_NAME_CHARS and is_password_input_name(leaf))
    )


def _is_sensitive_header_name(name: str) -> bool:
    # Any words can stand in front of a credential's name, as in `x-csrf-token` or `x-upstream-api-key-2`. A header also
    # carries a form field's name such as `x-pin`.
    unprefixed = name[2:] if name.lower().startswith("x-") else name
    return _normalized_name(name).rstrip("0123456789").endswith(_NORMALIZED_HEADER_NAME_ENDINGS) or _is_sensitive_name(
        unprefixed, _NORMALIZED_FORM_FIELD_NAMES
    )


_JSON_STRING_BODY = r'(?:[^"\\]|\\.)*'
_DIGEST_RESPONSE_VALUE_RE = re.compile(r'(?:\\?")?[^"\\,\r\n]{0,256}')
_JSON_TEXT_LEADING_CHARS = "\ufeff \t\r\n"
_TRAILING_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9]{1,5}\Z")
# A quoted or `=`-delimited value, so the text scan applies the same whole-value hex rule as the parsed walk.
_DELIMITED_HEX_VALUE_RE = re.compile(r'(?<=")[0-9A-Fa-f]{32,}(?=\\?")|(?<==)[0-9A-Fa-f]{32,}(?![A-Za-z0-9_.~%+-])')
_MAX_BASE64_POST_DATA_CHARS = 16 * 1024 * 1024
# Urlencoding encodes both, so raw whitespace or a quote means the text is not urlencoded; a trailing newline or space
# is tolerated, since senders often append one.
_NOT_URLENCODED_RE = re.compile(r'[\s"]')


@dataclasses.dataclass(frozen=True)
class _NamedValueScrub:
    """Blanks the value of each `name=value` pair in unparsed text whose name the parsed path's name rule flags.
    The pattern only finds bounded candidate names, so it stays linear; the name rule decides."""

    pattern: re.Pattern[str]
    is_sensitive: Callable[[str], bool]

    def scrub(self, text: str) -> str:
        return self.pattern.sub(
            lambda m: m.group(1) + REDACTED_SECRET_PLACEHOLDER if self.is_sensitive(m.group("name")) else m.group(),
            text,
        )


_NAME_CHARS = r"A-Za-z0-9_.\-\[\]$:%"
_URLENCODED_NAME_VALUE_RE = re.compile(rf"(?<![{_NAME_CHARS}])((?P<name>[{_NAME_CHARS}]{{1,128}})=)[^&#\"\s\\]*")
_NAME_VALUE_PAIR_RE = re.compile(r'("name"\s*:\s*"(?P<name>[^"\\]{1,256})"\s*,\s*"value"\s*:\s*")' + _JSON_STRING_BODY)
_SENSITIVE_NAME_VALUE_PAIR_SCRUB = _NamedValueScrub(_NAME_VALUE_PAIR_RE, _is_sensitive_header_name)
_NAMED_FORM_VALUE_SCRUB = _NamedValueScrub(
    _URLENCODED_NAME_VALUE_RE, lambda name: _is_sensitive_name(name, _NORMALIZED_FORM_FIELD_NAMES)
)
_NAMED_QUERY_VALUE_SCRUB = _NamedValueScrub(
    _URLENCODED_NAME_VALUE_RE, lambda name: _is_sensitive_name(name, _NORMALIZED_QUERY_PARAM_NAMES)
)
_JSON_VALUE_FIELD_RE = re.compile(r'("value"\s*:\s*")' + _JSON_STRING_BODY)
_COOKIES_ARRAY_START_RE = re.compile(r'"cookies"\s*:\s*\[')
_JSON_STRING_RE = re.compile(r'"(?P<body>[^"\\]*(?:\\.[^"\\]*)*)(?P<end>"|\\?\Z)')
_URL_DELIMITER_RE = re.compile(r"([/?&=#;])")
_JSON_DELIMITER_RE = re.compile(r'((?:\\+(?:u[0-9A-Fa-f]{4}|[bfnrt/])?|[\[\]{}",:])+\s*)')
_HAR_ENTRIES_START_RE = re.compile(r'"entries"\s*:\s*\[')
_JSON_LIST_GAP_RE = re.compile(r"[\s,]*")
_JSON_ARRAY_TOKEN_RE = re.compile(r'"' + _JSON_STRING_BODY + r'"?|[\[\]]|[^"\[\]]+')

# Source constants: BitwardenConstants.TOTP, OnePasswordConstants.TOTP, AzureVaultConstants.TOTP.
_TOTP_SENTINEL_VALUES = frozenset({"BW_TOTP", "OP_TOTP", "AZ_TOTP"})


def clears_numeric_secret_floor(value: str) -> bool:
    """Whether an all-digit value is long enough to scrub without colliding with ordinary content.

    `_is_redactable_otp_value` deliberately omits this floor, so short runtime codes still redact in
    diagnostics. Callers scrubbing data the customer asked for apply it, so a 4-digit code cannot
    rewrite the year out of a date.
    """
    return not (value.isdigit() and len(value) < MIN_NUMERIC_SECRET_LENGTH)


def is_redactable_secret_value(value: Any, secrets: Mapping[str, Any]) -> bool:
    if not isinstance(value, str):
        return False
    if len(value) < MIN_SECRET_LENGTH:
        return False
    if not clears_numeric_secret_floor(value):
        return False
    if value in secrets:
        return False
    return value not in _TOTP_SENTINEL_VALUES


def _is_redactable_otp_value(value: Any, secrets: Mapping[str, Any]) -> bool:
    if not isinstance(value, str):
        return False
    if len(value) < MIN_SECRET_LENGTH:
        return False
    if value in secrets:
        return False
    return value not in _TOTP_SENTINEL_VALUES


def collect_redactable_secret_values(
    secrets: Mapping[str, Any], extra_values: Iterable[Any] = (), otp_values: Iterable[Any] = ()
) -> set[str]:
    values: set[str] = set()
    for value in [*secrets.values(), *extra_values]:
        if is_redactable_secret_value(value, secrets):
            values.add(value)
    for value in otp_values:
        if _is_redactable_otp_value(value, secrets):
            values.add(value)
    return values


def collect_secret_values_at_any_length(secrets: Mapping[str, Any], otp_values: Iterable[Any] = ()) -> set[str]:
    """For a consumer that replaces exact values and applies no floor of its own. Placeholder ids and
    TOTP routing markers are not secret values, so they stay out."""
    return {
        value
        for value in [*secrets.values(), *otp_values]
        if isinstance(value, str) and value and value not in secrets and value not in _TOTP_SENTINEL_VALUES
    }


def expand_secret_encodings(value: str) -> set[str]:
    return page_tree_forms(
        {
            value,
            urllib.parse.quote(value, safe=""),
            urllib.parse.quote_plus(value),
            json.dumps(value)[1:-1],
            json.dumps(value, ensure_ascii=False)[1:-1],
            html.escape(value, quote=True),
            base64.b64encode(value.encode()).decode(),
        }
    )


def _by_first_character(branches: Iterable[tuple[str, str]]) -> str:
    """The pattern of the branches, each given as its first character and the pattern of the rest. `re` tries every
    branch at every position, so those with the same first character share one."""
    rests: dict[str, list[str]] = {}
    for first, rest in branches:
        rests.setdefault(re.escape(first), []).append(rest)
    return "|".join(f"{first}(?:{'|'.join(rest)})" for first, rest in rests.items()) or r"(?!)"


@functools.lru_cache(maxsize=64)
def _compiled_secret_pattern(
    variants: frozenset[str],
    boundary_all_lengths: bool = False,
    match_inside_words: bool = False,
    digits_match_anywhere: bool = False,
    match_after_escapes: bool = False,
) -> re.Pattern[str]:
    branches = []
    after_escapes: dict[str, list[str]] = {}
    for variant in sorted(variants, key=len, reverse=True):
        rest = re.escape(variant[1:])
        anchored = not match_inside_words and (boundary_all_lengths or len(variant) < MIN_UNANCHORED_SECRET_LENGTH)
        if anchored and not (digits_match_anywhere and variant.isascii() and variant.isdigit()):
            if match_after_escapes:
                after_escapes.setdefault(variant[0], []).append(rest)
                continue
            rest = rf"(?<![A-Za-z0-9]{re.escape(variant[0])}){rest}(?![A-Za-z0-9])"
        branches.append((variant[0], rest))
    # Last, because each variant that matches anywhere is longer. One check of the start serves all that share it.
    for character, rests in after_escapes.items():
        first = re.escape(character)
        starts = [rf"(?<![A-Za-z0-9]{first})", *(rf"(?<={escape}{first})" for escape in _ESCAPES_BEFORE_A_WORD)]
        branches.append((character, f"(?:{'|'.join(starts)})(?:{'|'.join(rests)})(?![A-Za-z0-9])"))
    return re.compile(_by_first_character(branches))


@functools.lru_cache(maxsize=64)
def _compiled_placeholder_id_pattern(placeholder_ids: frozenset[str]) -> re.Pattern[str]:
    # Longest first so an id that prefixes another ("placeholder_ab12" before
    # "placeholder_ab12_password") cannot leave the suffix exposed to the secret pattern.
    return re.compile("|".join(re.escape(token) for token in sorted(placeholder_ids, key=len, reverse=True)))


def redact_secrets_from_text(
    text: str,
    secret_values: Collection[str],
    *,
    boundary_all_lengths: bool = False,
    match_inside_words: bool = False,
    digits_match_anywhere: bool = False,
    match_after_escapes: bool = False,
    placeholder_ids: Collection[str] = (),
    keep_length: bool = False,
) -> str:
    """Replace every registered secret variant found in ``text`` with a placeholder.

    By default, secrets of 8+ characters match as a plain substring (matches inside a longer
    alphanumeric run too), which suits free-form prose logs. ``boundary_all_lengths=True`` anchors
    every secret length to token boundaries instead, for structured data where a short secret can
    legitimately be a substring of an unrelated longer value (e.g. "Sunshine1" inside "MySunshine1Co").
    ``match_inside_words=True`` scans every variant even inside words and placeholder-like tokens,
    for rejecting values that must never carry a registered secret. ``digits_match_anywhere=True``
    lets a short all-digit secret match next to other digits or letters too, for records such as HARs.
    ``match_after_escapes=True`` also matches an anchored secret right after an escape such as ``\\n`` or ``%2F``, for
    text that goes to a model. It does not go together with ``digits_match_anywhere``.
    ``keep_length=True`` writes `SECRET_MASK` for each character of a secret instead of one placeholder.

    ``placeholder_ids`` are the run's registered secret ids, exempted so a resolvable token survives
    the scrub (a credential field name such as ``placeholder_ab12_password`` would otherwise be
    rewritten by a secret whose value is literally "password"). The exemption is exact: text that
    merely looks like an id is redacted like any other text, so a secret rendered straight after the
    literal ``placeholder_`` prefix cannot ride out on the shape alone.
    """
    if not text or not secret_values:
        return text
    redact = _secret_text_redactor(
        secret_values,
        boundary_all_lengths=boundary_all_lengths,
        match_inside_words=match_inside_words,
        digits_match_anywhere=digits_match_anywhere,
        match_after_escapes=match_after_escapes,
        placeholder_ids=placeholder_ids,
        keep_length=keep_length,
    )
    return redact(text) if redact else text


def _secret_text_redactor(
    secret_values: Collection[str],
    *,
    boundary_all_lengths: bool = False,
    match_inside_words: bool = False,
    digits_match_anywhere: bool = False,
    match_after_escapes: bool = False,
    placeholder_ids: Collection[str] = (),
    other_values: Collection[str] = (),
    keep_length: bool = False,
) -> Callable[[str], str] | None:
    """One of ``other_values`` is only replaced where one of ``secret_values`` cuts it."""
    variants = {
        variant for secret_value in secret_values for variant in expand_secret_encodings(secret_value) if variant
    }
    if not variants:
        return None
    pattern = _compiled_secret_pattern(
        frozenset(variants), boundary_all_lengths, match_inside_words, digits_match_anywhere, match_after_escapes
    )
    values = frozenset(filter(None, (*secret_values, *other_values)))

    def replace(text: str) -> str:
        first = pattern.search(text)
        if first is None:
            return text
        spans = _packed_spans(match.span() for match in every_match(pattern, text, first.start()))
        # A page can write a value in a way that `variants` lacks, such as a number in groups. Where it then begins
        # with another value or overlaps one, only that other one would be found.
        spans = _with_saved_values_they_cut(text, spans, values, ())
        return _mask_packed_spans(text, spans) if keep_length else _replace_packed_spans(text, spans)

    exempt_ids = frozenset(token for token in placeholder_ids if token)
    if match_inside_words or not exempt_ids:
        return replace
    exempt_pattern = _compiled_placeholder_id_pattern(exempt_ids)

    def redact(text: str) -> str:
        segments: list[str] = []
        scanned = 0
        for match in exempt_pattern.finditer(text):
            segments.append(replace(text[scanned : match.start()]))
            segments.append(match.group())
            scanned = match.end()
        segments.append(replace(text[scanned:]))
        return "".join(segments)

    return redact


# A shorter piece of base64 text also occurs in unrelated tokens.
_MIN_EMBEDDED_BASE64_CHARS = 6
_DIGIT_GROUPING_RE = re.compile(r"[\s-]")


def _any_of(texts: Collection[str]) -> str:
    """The pattern of the longest match in ``texts``. A number also matches in groups, as pages show a card number."""
    longest_first = sorted(texts, key=len, reverse=True)
    return "|".join(r"[\s+-]*".join(text) if text.isdigit() else re.escape(text) for text in longest_first) or r"(?!)"


class _SavedValueScrub:
    """Takes saved credential values out of one field of a HAR, whatever their length. A short number counts only as
    the whole field, so a size, a time or an id keeps its digits."""

    def __init__(
        self, values: Collection[str], secret_values: Collection[str], placeholder_ids: Collection[str]
    ) -> None:
        # A page that sends JSON as a form without encoding it turns each `+` into a space.
        texts = {*values, *map(urllib.parse.unquote_plus, values)}
        numbers = {number for text in texts if (number := _DIGIT_GROUPING_RE.sub("", text)).isdigit()}
        words = {text for text in texts if _DIGIT_GROUPING_RE.sub("", text) not in numbers}
        # The longest match goes first, so another secret that holds one of these values leaves nothing behind.
        words |= {secret for secret in secret_values if any(text in secret for text in words)}
        whole: set[str] = set()
        embedded: set[str] = set()
        for text in {*texts, *numbers}:
            raw = text.encode()
            whole |= {text, raw.hex(), raw.hex().upper()}
            if len(raw.hex()) >= MIN_UNANCHORED_SECRET_LENGTH:
                embedded |= {raw.hex(), raw.hex().upper()}
            for encode in (base64.b64encode, base64.urlsafe_b64encode):
                whole.add(encode(raw).decode().rstrip("="))
                # In a longer base64 text the characters depend on where the value starts, so all three offsets count.
                for offset in range(3):
                    part = encode(b"\0" * offset + raw).decode()[-(-offset * 8 // 6) : (offset + len(raw)) * 8 // 6]
                    if len(part) >= _MIN_EMBEDDED_BASE64_CHARS:
                        embedded.add(part)
        self._redact_words = _secret_text_redactor(words, placeholder_ids=placeholder_ids, other_values=numbers) or (
            lambda text: text
        )
        self._long_number = re.compile(_any_of([text for text in numbers if len(text) >= MIN_UNANCHORED_SECRET_LENGTH]))
        self._embedded = re.compile(_any_of(embedded))
        self._value_or_punctuation = re.compile(rf"({_any_of(whole)})|[\W_]")
        self._json_scrub = _JsonScrub(self._scrub_inside_json, self._scrub_inside_json, [])

    def scrub(self, field: str) -> str:
        if _looks_like_json(field):
            # A number becomes a string, so the text still parses.
            return _redact_json_string(field, self._json_scrub, 0)
        if _looks_like_json(decoded := percent_decoded(field)) and self.scrub(decoded) != decoded:
            return REDACTED_SECRET_PLACEHOLDER
        return self._scrub_piece(field)

    def scrub_in_pieces(self, text: str) -> str:
        """For text that does not parse, so its fields are unknown: it is taken apart as an address is."""
        return self.scrub("".join(map(self.scrub, _URL_DELIMITER_RE.split(text))))

    def _scrub_inside_json(self, text: str) -> str:
        """Each value inside is a field of its own, and so is the whole text, which a value can span."""
        pieces = _JSON_DELIMITER_RE.split(self._redact_words(text))
        return self._scrub_piece("".join(map(self._scrub_piece, pieces)))

    def _scrub_piece(self, field: str) -> str:
        decoded = html.unescape(percent_decoded(field))
        if self._holds_only_values(decoded) or self._embedded.search(decoded):
            return REDACTED_SECRET_PLACEHOLDER
        scrubbed = self._replace(field)
        if decoded == field:
            return scrubbed
        # A script can leave characters as they are that a form escapes; then only the decoded text shows the value.
        decoded = html.unescape(percent_decoded(scrubbed))
        return scrubbed if self._replace(decoded) == decoded else REDACTED_SECRET_PLACEHOLDER

    def _holds_only_values(self, text: str) -> bool:
        """Nothing but saved values and punctuation, such as a password and a code in one field."""
        position, found = 0, False
        while match := self._value_or_punctuation.match(text, position):
            position, found = match.end(), found or match[1] is not None
        return found and position == len(text)

    def _replace(self, text: str) -> str:
        text = self._redact_words(text)
        return replace_spans(text, (match.span() for match in every_match(self._long_number, text)))


# Where a saved value stands alone in text: no letter, digit or `_` touches it, and no `-` or `.` joins it to one. Thai,
# Chinese, Japanese and Korean put no space between a value and the next word, so their letters do not count.
_LETTER = r"(?=\w)[\0-\u0dff\u1e00-\u1fff]"
# An escape before the value ends in a letter or a digit that is no part of the text, unless it stands for one itself.
_ESCAPED_LETTER = r"(?:3\d|[46][1-9A-Fa-f]|[57][\dAa]|5[Ff])"


def _escapes_except(escaped_letter: str) -> tuple[str, ...]:
    other = rf"(?!{escaped_letter})[0-9A-Fa-f]{{2}}"
    return (r"\\[nrt]", rf"\\x{other}", rf"\\u00{other}", r"\\u(?!00)[0-9A-Fa-f]{4}", rf"%{other}", rf"%25{other}")


# `_` separates words where a secret is matched as a word, so an escaped one does too.
_ESCAPES_BEFORE_A_WORD = (r"\\[bf]", *_escapes_except(r"(?:3\d|[46][1-9A-Fa-f]|[57][\dAa])"))
_UNTOUCHED_START = rf"(?:(?<!{_LETTER})|{'|'.join(f'(?<={escape})' for escape in _escapes_except(_ESCAPED_LETTER))})"
_UNTOUCHED_END = rf"(?!{_LETTER}|(?:%(?:25)?|\\x|\\u00){_ESCAPED_LETTER})"
_UNTOUCHED_START_RE, _UNTOUCHED_END_RE = re.compile(_UNTOUCHED_START), re.compile(_UNTOUCHED_END)
_ALONE_START = rf"{_UNTOUCHED_START}(?<!{_LETTER}[-.])"
_ALONE_END = rf"{_UNTOUCHED_END}(?![-.]{_LETTER})"
# A number in an amount, a date or a time, or next to a currency sign on its line, is another number.
_CURRENCY = "[$¢-¥฿₠-⃀＄￠￡￥￦円元圓원]"
_NUMBER_START = _ALONE_START + rf"(?<!\d[,/:])(?<!{_CURRENCY})(?<!{_CURRENCY}[^\S\n])(?<!{_CURRENCY}&nbsp;)"
_NUMBER_END = _ALONE_END + rf"(?![,/:]\d|(?:[^\S\n]|&nbsp;)?{_CURRENCY})"
_DIGIT_GAP = r"(?:[\s+-]|%20|&nbsp;|\\u00a0)?"
# Also one that was escaped again, such as `%2521`.
_URL_ESCAPE = re.compile(rb"%(?:25)*[0-9A-Fa-f]{2}")


def _url_spellings(character: str) -> list[tuple[str, str]]:
    """The spellings of a character in a URL, as branches. Tools differ in which characters they escape, and an address
    inside another one is escaped twice."""
    if character.isascii() and character.isalnum():
        return [(character, "")]
    plain = [" ", "+"] if character == " " else [character]
    escaped = ["%".join(f"(?:25)?{byte:02X}" for byte in text.encode()) for text in plain]
    return [*((text, "") for text in plain), *(("%", f"(?i:{text})") for text in escaped)]


def _url_branches(text: str) -> list[tuple[str, str]]:
    """The text, plain or as it stands in a URL."""
    rest = re.sub("[^A-Za-z0-9]", lambda special: f"(?:{_by_first_character(_url_spellings(special[0]))})", text[1:])
    return [(first, end + rest) for first, end in _url_spellings(text[0])]


@dataclasses.dataclass(frozen=True)
class _SavedValuePatterns:
    """Every spelling of the values. Words and numbers have their own, because both can begin at the same place."""

    # Fast, so it finds the places. It tries the words before the numbers.
    anywhere: re.Pattern[str]
    number: re.Pattern[str]
    word_alone: re.Pattern[str]
    number_alone: re.Pattern[str]


@functools.lru_cache(maxsize=64)
def _saved_value_patterns(values: frozenset[str]) -> _SavedValuePatterns:
    # Not `1-2`: the number 12 stands on many pages.
    numbers = {number for text in values if (number := _DIGIT_GROUPING_RE.sub("", text)).isdigit() and len(number) > 2}
    # Only these two: a secret can be a whole JSON file, and the mixed form of each sign costs time.
    in_url = {text for value in values for text in (value, base64.b64encode(value.encode()).decode())}
    spellings = in_url.union(*map(expand_secret_encodings, values)) - numbers
    word_branches: list[tuple[str, str]] = []
    # The one that takes the most text goes first, so a value that begins with another one leaves nothing behind. What
    # it takes varies with the URL escapes, so each escape counts as the one byte that it stands for.
    for text in sorted(spellings, key=lambda text: len(_URL_ESCAPE.sub(b"%", text.encode())), reverse=True):
        word_branches += _url_branches(text) if text in in_url else [(text[0], re.escape(text[1:]))]
    number_branches = [
        (text[0], (_DIGIT_GAP if len(text) >= MIN_NUMERIC_SECRET_LENGTH else "").join(text)[1:])
        for text in sorted(numbers, key=len, reverse=True)
    ]
    word, number = _by_first_character(word_branches), _by_first_character(number_branches)
    return _SavedValuePatterns(
        anywhere=re.compile(_by_first_character([*word_branches, *number_branches])),
        number=re.compile(number),
        word_alone=re.compile(f"{_ALONE_START}(?:{word}){_ALONE_END}"),
        number_alone=re.compile(f"{_NUMBER_START}(?:{number}){_NUMBER_END}"),
    )


def saved_value_redactor(values: Collection[str]) -> Callable[[str], str]:
    """Replaces a saved credential value of any length where it stands alone in text, so a longer word or number that
    holds the same characters stays as it is."""
    patterns = _saved_value_patterns(frozenset(values))

    def redact(text: str) -> str:
        if patterns.anywhere.search(text) is None:
            return text
        return replace_spans(text, _saved_value_spans(text, patterns))

    return redact


def _saved_value_spans(
    text: str, patterns: _SavedValuePatterns, *, inside_words: bool = False
) -> Iterator[tuple[int, int]]:
    """Where a value stands alone. With ``inside_words`` also where a long one is part of a longer word, and where a `-`
    or `.` joins a short one to a word."""
    for found in every_match(patterns.anywhere, text):
        start = found.start()
        # Both kinds are tried, because a value such as `6431 5278` can also be the start of a longer number.
        alone = (patterns.word_alone.match(text, start), patterns.number_alone.match(text, start))
        ends = [match.end() for match in alone if match]
        if inside_words:
            inside = (found, patterns.number.match(text, start))
            end = max(match.end() for match in inside if match)
            if end - start >= MIN_UNANCHORED_SECRET_LENGTH or (
                _UNTOUCHED_START_RE.match(text, start) and _UNTOUCHED_END_RE.match(text, end)
            ):
                ends.append(end)
        if ends:
            yield start, max(ends)


def redact_multi_field_totp_artifact_bytes(data: bytes, placeholder_ids: Collection[str] = ()) -> bytes:
    task_ids = skyvern_context.multi_field_totp_masking_task_ids()
    if not task_ids:
        return data
    text = data.decode("utf-8", errors="replace")
    forms = set().union(*(skyvern_context._multi_field_totp_mask_context(task_id)[2] for task_id in task_ids))
    masked = text
    if skyvern_context.multi_field_totp_artifact_scan_allowed(len(data)):
        try:
            decoded = json.loads(text) if text.lstrip().startswith(("{", "[", '"')) else None
        except (ValueError, RecursionError):
            decoded = None
        if decoded is not None:

            def mask_value(value: Any) -> Any:
                if isinstance(value, str):
                    return redact_secrets_from_text(
                        skyvern_context.mask_multi_field_totp_artifact_text(
                            value, replacement=REDACTED_SECRET_PLACEHOLDER
                        ),
                        forms,
                        placeholder_ids=placeholder_ids,
                    )
                if isinstance(value, dict):
                    return {key: mask_value(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [mask_value(item) for item in value]
                return value

            masked_value = mask_value(decoded)
            if masked_value != decoded:
                masked = json.dumps(masked_value)
        else:
            masked = skyvern_context.mask_multi_field_totp_artifact_text(text, replacement=REDACTED_SECRET_PLACEHOLDER)
    literal_forms = {form for form in forms if any(variant in masked for variant in expand_secret_encodings(form))}
    masked = redact_secrets_from_text(masked, literal_forms, placeholder_ids=placeholder_ids)
    return data if masked == text else masked.encode()


def redact_secrets_from_bytes(
    data: bytes,
    secret_values: Collection[str],
    *,
    multi_field_totp: bool = True,
    digits_match_anywhere: bool = False,
    placeholder_ids: Collection[str] = (),
) -> bytes:
    if multi_field_totp:
        data = redact_multi_field_totp_artifact_bytes(data, placeholder_ids)
    text = data.decode("utf-8", errors="replace")
    return redact_secrets_from_text(
        text, secret_values, digits_match_anywhere=digits_match_anywhere, placeholder_ids=placeholder_ids
    ).encode()


_MAX_NESTED_JSON_TEXT_DEPTH = 4
# JSON is written with these words.
_JSON_WORDS = frozenset({"true", "false", "null"})


def redact_secrets_from_json_bytes(
    data: bytes, secret_values: Collection[str], *, placeholder_ids: Collection[str] = ()
) -> bytes | None:
    """Scrub a JSON document value by value, or return None when ``data`` is not JSON; the caller then
    scrubs the bytes as text.

    A byte-level scrub turns a number-valued secret into a bare placeholder, which is not valid JSON, and
    misses a secret inside JSON text carried in a string, where it is escaped twice.
    """
    redact = _secret_text_redactor(secret_values, placeholder_ids=placeholder_ids)
    if redact is None:
        return data
    try:
        text = data.decode("utf-8")
        if not _json_text_could_hold_secret(text, secret_values):
            return data
    except ValueError:
        return None
    redact_json = _secret_text_redactor({*secret_values} - _JSON_WORDS, placeholder_ids=placeholder_ids) or str
    return _redact_json_document(data, text, _JsonScrub(redact, redact_json, _secret_documents(secret_values, redact)))


def redact_saved_values_from_json_bytes(data: bytes, values: Collection[str]) -> bytes | None:
    """`redact_secrets_from_json_bytes` with the rule of `saved_value_redactor`."""
    redact = saved_value_redactor(values)
    try:
        text = data.decode("utf-8-sig")
    except ValueError:
        return None
    # The screen does not know a number that stands in groups, nor a value that a URL holds only partly escaped. If JSON
    # escapes a character of it too, only its letters and digits stand in the text as they are.
    words = {
        max(re.findall("[A-Za-z0-9]+", value), key=len, default="")
        for value in values
        if json.dumps(value) != f'"{value}"' and _parse_secret_document(value) is None
    }
    if not _json_text_could_hold_secret(text, {*values, *words}) and redact(text) == text:
        return data
    anywhere = _saved_value_patterns(frozenset(values)).anywhere
    redact_json = saved_value_redactor({*values} - _JSON_WORDS)
    scrub = _JsonScrub(redact, redact_json, _secret_documents(values, redact), anywhere)
    return _redact_json_document(data, text, scrub)


def _redact_json_document(data: bytes, text: str, scrub: "_JsonScrub") -> bytes | None:
    # A short value that spans several strings and numbers of the file is there by chance, and the file must parse.
    redact = scrub.redact_json if scrub.anywhere is None else str
    try:
        parsed, numbers_replaced = _load_json_for_redaction(text, scrub.redact)
        walked = _redact_json_value(parsed, scrub, 0)
        # allow_nan=False: a float past the double range parses as inf, which would be written as Infinity.
        serialized = json.dumps(walked, ensure_ascii=False, allow_nan=False)
        compact = json.dumps(walked, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (json.JSONDecodeError, RecursionError):
        return None
    except ValueError:
        # Duplicate keys, or a NaN or out-of-range float that cannot be written back: each string token is
        # scrubbed in place, which keeps the nested layers covered and the source spelling intact.
        try:
            return _encode_json_text(redact(_redact_json_string_tokens(text, scrub, 0)))
        except RecursionError:
            return None
    # A secret that spans keys and values is invisible to the walk, so the walked text is scanned too.
    if redact(serialized) != serialized:
        return _encode_json_text(redact(serialized))
    if redact(compact) != compact:
        return _encode_json_text(redact(compact))
    if walked == parsed and not numbers_replaced:
        return data
    return _encode_json_text(serialized)


# Printable ASCII that no JSON serializer escapes, at any nesting depth, unless it writes the character
# as a `\u00XX` escape (`/`, `'`, `<`, `>` and `&` have escaping serializers, so they are left out).
_JSON_ESCAPE_STABLE_RUN = re.compile(r"[ !#-%(-.0-;=?-\[\]-~]+")
_JSON_PRINTABLE_ASCII_ESCAPE = re.compile(r"\\u00[2-7][0-9a-fA-F]")


def _json_text_could_hold_secret(text: str, secret_values: Collection[str]) -> bool:
    # A decoded match implies that each of a variant's escape-stable runs appears literally, so a miss
    # rules the secret out at every escaping depth. Word boundaries are ignored on purpose.
    screen = _json_secret_screen(frozenset(secret_values))
    if screen is None or _JSON_PRINTABLE_ASCII_ESCAPE.search(text) is not None:
        return True
    if screen.pattern is not None and screen.pattern.search(text) is not None:
        return True
    return any(all(run in text for run in runs) for runs in screen.documents)


@dataclasses.dataclass(frozen=True)
class _JsonSecretScreen:
    # One alternation over each plain secret variant's longest run, scanned once.
    pattern: re.Pattern[str] | None
    # A document-valued secret's text leads with a key such as `username`, which ordinary artifacts hold,
    # so all of its runs are required, longest first.
    documents: tuple[tuple[str, ...], ...]


@functools.lru_cache(maxsize=64)
def _json_secret_screen(secret_values: frozenset[str]) -> _JsonSecretScreen | None:
    anchors: set[str] = set()
    documents: set[tuple[str, ...]] = set()
    for value in secret_values:
        document = _parse_secret_document(value)
        for variant in expand_secret_encodings(value):
            runs = _JSON_ESCAPE_STABLE_RUN.findall(variant)
            if not runs:
                # Nothing in it survives escaping unchanged (non-ASCII or quote-only), so always parse.
                return None
            if document is None:
                anchors.add(max(runs, key=len))
            else:
                documents.add(_screen_runs(runs))
        if document is not None:
            # A document matched by value appears with each key and string leaf as a JSON string, at any
            # depth and in any formatting, so every run of those strings does too.
            runs = [run for text in _document_strings(document) for run in _JSON_ESCAPE_STABLE_RUN.findall(text)]
            if not runs:
                # Only numbers, booleans and nulls, whose spelling can differ, so always parse.
                return None
            documents.add(_screen_runs(runs))
    pattern = (
        re.compile("|".join(re.escape(anchor) for anchor in sorted(anchors, key=len, reverse=True)))
        if anchors
        else None
    )
    return _JsonSecretScreen(pattern, tuple(documents))


def _screen_runs(runs: list[str]) -> tuple[str, ...]:
    return tuple(sorted(set(runs), key=len, reverse=True))


def _parse_secret_document(value: str) -> dict[str, Any] | list[Any] | None:
    if value.lstrip()[:1] not in ("{", "["):
        return None
    try:
        document = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return document if isinstance(document, dict | list) and document else None


def _document_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _document_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _document_strings(item)


def _secret_documents(secret_values: Collection[str], redact: Callable[[str], str]) -> list[Any]:
    # A registered value can be a whole JSON document (a stored secret string); in a parsed artifact it is
    # structure, not text, so it is matched by value. It is parsed like the artifact, so a registered number
    # inside it compares as the same placeholder.
    documents = []
    for value in secret_values:
        if _parse_secret_document(value) is None:
            continue
        try:
            documents.append(_load_json_for_redaction(value, redact)[0])
        except (ValueError, RecursionError):
            # The redaction parse rejects duplicate keys; a plain parse keeps the last copy.
            documents.append(json.loads(value))
    return documents


@dataclasses.dataclass(frozen=True)
class _JsonScrub:
    redact: Callable[[str], str]
    # For JSON text read as a whole. It leaves out `_JSON_WORDS`, whose bare form is no value there.
    redact_json: Callable[[str], str]
    documents: list[Any]
    # Set when `redact` looks at what stands next to a value; it finds the value whatever stands there.
    anywhere: re.Pattern[str] | None = None

    def redact_dump(self, text: str) -> str:
        """Scrubs JSON text that stands in a string, as text."""
        # An escape can hide what stands next to a value, or look like its first letter.
        return text if self.anywhere is not None and "\\" in text else self.redact_json(text)


def _load_json_for_redaction(
    text: str | bytes, redact: Callable[[str], str], *, reject_duplicate_keys: bool = True
) -> tuple[Any, bool]:
    # Numbers are checked on their source digits, which a parsed float may round away. Duplicate keys
    # raise, because the parse would drop an earlier copy that may hold the secret.
    numbers_replaced = False

    def number(raw: str, convert: Callable[[str], Any]) -> Any:
        nonlocal numbers_replaced
        if redact(raw) != raw:
            numbers_replaced = True
            return REDACTED_SECRET_PLACEHOLDER
        value = convert(raw)
        # The dump re-spells the number (1.2345678e7 is written as 12345678.0), so that spelling is checked too.
        spelled = json.dumps(value)
        if redact(spelled) != spelled:
            numbers_replaced = True
            return REDACTED_SECRET_PLACEHOLDER
        return value

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    parsed = json.loads(
        text,
        object_pairs_hook=unique_keys if reject_duplicate_keys else None,
        parse_int=lambda raw: number(raw, int),
        parse_float=lambda raw: number(raw, float),
    )
    return parsed, numbers_replaced


def unused_json_key(key: str, used: Collection[str]) -> str:
    """Values that are keys of one object all get the same placeholder; a number keeps every entry."""
    if key not in used:
        return key
    numbered = (f"{key}#{number}" for number in itertools.count(2))
    return next(name for name in numbered if name not in used)


def _redact_json_value(value: Any, scrub: _JsonScrub, depth: int) -> Any:
    if isinstance(value, str):
        return _redact_json_string(value, scrub, depth)
    if isinstance(value, dict | list) and scrub.documents and value in scrub.documents:
        return REDACTED_SECRET_PLACEHOLDER
    if isinstance(value, dict):
        walked: dict[str, Any] = {}
        for key, item in value.items():
            redacted_key = unused_json_key(_redact_json_string(key, scrub, depth), walked)
            walked[redacted_key] = _redact_json_value(item, scrub, depth)
        return walked
    if isinstance(value, list):
        return [_redact_json_value(item, scrub, depth) for item in value]
    return value


def _redact_json_string(value: str, scrub: _JsonScrub, depth: int) -> str:
    redacted_text = scrub.redact(value)
    # A whole-string match wins: the registered secret can itself be a JSON document.
    if redacted_text == REDACTED_SECRET_PLACEHOLDER:
        return redacted_text
    json_text = value.lstrip(_JSON_TEXT_LEADING_CHARS)
    if (
        depth < _MAX_NESTED_JSON_TEXT_DEPTH
        and json_text[:1] in ("{", "[")
        and (
            "\\" in value
            or redacted_text != value
            or scrub.documents
            or (scrub.anywhere is not None and scrub.anywhere.search(value))
        )
    ):
        try:
            nested, numbers_replaced = _load_json_for_redaction(json_text, scrub.redact)
        except (json.JSONDecodeError, RecursionError):
            nested, numbers_replaced = None, False
        except ValueError:
            # Duplicate keys: the parse would drop a copy, so the string tokens are scrubbed in place.
            return scrub.redact_dump(_redact_json_string_tokens(value, scrub, depth + 1))
        if isinstance(nested, dict | list):
            walked = _redact_json_value(nested, scrub, depth + 1)
            if walked != nested or numbers_replaced:
                # A match the decoded walk cannot see (one spanning keys and values) is scrubbed as text.
                return scrub.redact_dump(json.dumps(walked, ensure_ascii=False))
            if redacted_text != value:
                return scrub.redact_dump(value)
    return redacted_text


def _encode_json_text(text: str) -> bytes:
    # A lone surrogate from a split emoji cannot be encoded; written as an escape it stays valid JSON.
    return text.encode("utf-8", "backslashreplace")


_JSON_TOKEN = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


def _redact_json_string_tokens(text: str, scrub: _JsonScrub, depth: int) -> str:
    # Keeps the source spelling of everything but a changed string or number, so text that cannot
    # round-trip through a parse still gets each string's nested JSON layers decoded and scrubbed.
    def replace(match: re.Match[str]) -> str:
        token = match.group()
        if token[0] != '"':
            # As in the parse, a matched number becomes the placeholder string so the text still parses.
            return json.dumps(REDACTED_SECRET_PLACEHOLDER) if scrub.redact(token) != token else token
        try:
            value = json.loads(token)
        except ValueError:
            return token
        redacted = _redact_json_string(value, scrub, depth)
        return token if redacted == value else json.dumps(redacted, ensure_ascii=False)

    return _JSON_TOKEN.sub(replace, text)


def _close_after_last_whole_request(har_data: bytes) -> bytes | None:
    """A HAR that breaks off, without the request that it breaks off in. None if that is not what is wrong with it."""
    text = har_data.decode("utf-8", errors="ignore")
    if (entries := _HAR_ENTRIES_START_RE.search(text)) is None:
        return None
    decoder, end = json.JSONDecoder(), entries.end()
    try:
        while (gap := _JSON_LIST_GAP_RE.match(text, end)) is not None:
            _, end = decoder.raw_decode(text, gap.end())
    except (ValueError, RecursionError):
        pass
    # The driver writes the entries last.
    closed = f"{text[:end]}]}}}}".encode()
    return None if closed == har_data else closed


def redact_har_bytes(
    har_data: bytes,
    secret_values: Collection[str],
    *,
    saved_values: Collection[str] = (),
    multi_field_totp: bool = True,
    placeholder_ids: Collection[str] = (),
) -> bytes:
    """``secret_values`` are replaced wherever text holds them. ``saved_values``, the run's saved credential values of
    any length, are looked for field by field; the long ones are also replaced in text."""
    if not har_data.strip():
        return har_data
    # A JSON number in a HAR is a size, a time, a status or a port, so a saved value is not looked for in one.
    number_redact = _secret_text_redactor(
        [value for value in secret_values if value not in saved_values], digits_match_anywhere=True
    )
    secret_values = {*secret_values, *(value for value in saved_values if len(value) >= MIN_UNANCHORED_SECRET_LENGTH)}
    saved_value_scrub = _SavedValueScrub(saved_values, secret_values, placeholder_ids) if saved_values else None
    try:
        if number_redact is None:
            har, numbers_replaced = json.loads(har_data), False
        else:
            # A number holding a secret becomes the placeholder string, so the stored HAR still parses.
            har, numbers_replaced = _load_json_for_redaction(har_data, number_redact, reject_duplicate_keys=False)
    except Exception:
        # A driver that is stopped while it writes the file leaves a part of it.
        if (closed := _close_after_last_whole_request(har_data)) is not None:
            LOG.warning("HAR breaks off; storing it up to its last whole request", artifact_type="har")
            return redact_har_bytes(
                closed,
                secret_values,
                saved_values=saved_values,
                multi_field_totp=multi_field_totp,
                placeholder_ids=placeholder_ids,
            )
        LOG.warning("HAR is not valid JSON; storing it with a pattern scrub", artifact_type="har")
        # Exact values go first: the name scrub stops at a space or quote and would split a registered value.
        scrubbed = redact_secrets_from_bytes(
            har_data,
            secret_values,
            multi_field_totp=multi_field_totp,
            digits_match_anywhere=True,
            placeholder_ids=placeholder_ids,
        ).decode()
        if saved_value_scrub is not None:
            scrubbed = _JSON_STRING_RE.sub(
                lambda match: f'"{saved_value_scrub.scrub_in_pieces(match["body"])}{match["end"]}', scrubbed
            )
        return _pattern_scrub_har_text(scrubbed).encode()

    original_serialized_har = json.dumps(har)
    base64_containers: set[int] = set()

    def redact_body(container: Any) -> None:
        if not isinstance(container, dict) or not isinstance(container.get("text"), str):
            return
        if container.get("encoding") == "base64":
            _redact_base64_text(
                container, secret_values, multi_field_totp=multi_field_totp, placeholder_ids=placeholder_ids
            )
            base64_containers.add(id(container))
        else:
            container["text"] = _without_saved_values(container["text"])

    log = har.get("log", {}) if isinstance(har, dict) else {}
    entries = log.get("entries", []) if isinstance(log, dict) else []
    fallback_state = _HarRedactionState(secret_values, multi_field_totp, placeholder_ids, saved_value_scrub)
    state_token = _HAR_REDACTION_STATE.set(fallback_state)
    try:
        if isinstance(log, dict) and isinstance(log.get("pages"), list):
            for page in log["pages"]:
                if isinstance(page, dict) and isinstance(page.get("title"), str):
                    page["title"] = _without_saved_values(page["title"])
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                request = entry.get("request", {})
                response = entry.get("response", {})
                if isinstance(request, dict):
                    _redact_headers(request.get("headers", []))
                    _redact_query_string(request.get("queryString", []))
                    _redact_cookies(request.get("cookies", []))
                    if isinstance(request.get("url"), str):
                        request["url"] = _scrub_url(request["url"])
                    post_data = request.get("postData", {})
                    if isinstance(post_data, dict):
                        _redact_form_fields(post_data.get("params", []))
                        _redact_post_data_text(post_data)
                    redact_body(post_data)
                if isinstance(response, dict):
                    _redact_headers(response.get("headers", []))
                    _redact_cookies(response.get("cookies", []))
                    if isinstance(response.get("redirectURL"), str):
                        response["redirectURL"] = _scrub_url(response["redirectURL"])
                    content = response.get("content", {})
                    if isinstance(content, dict):
                        redact_body(content)
    finally:
        _HAR_REDACTION_STATE.reset(state_token)
    if fallback_state.count:
        LOG.warning(
            "Urlencoded HAR values did not parse; stored them with a pattern scrub",
            artifact_type="har",
            count=fallback_state.count,
        )

    if base64_containers:
        task_ids = skyvern_context.multi_field_totp_masking_task_ids() if multi_field_totp else set()
        forms = set().union(*(skyvern_context._multi_field_totp_mask_context(task_id)[2] for task_id in task_ids))
        scan_allowed = bool(task_ids) and skyvern_context.multi_field_totp_artifact_scan_allowed(len(har_data))
        combined_secrets = set(secret_values) | forms

        def mask_text(text: str) -> str:
            if scan_allowed:
                text = skyvern_context.mask_multi_field_totp_artifact_text(
                    text, replacement=REDACTED_SECRET_PLACEHOLDER
                )
            return redact_secrets_from_text(
                text, combined_secrets, digits_match_anywhere=True, placeholder_ids=placeholder_ids
            )

        def mask_value(value: Any) -> Any:
            if isinstance(value, str):
                return mask_text(value)
            if isinstance(value, dict):
                return {
                    key if id(value) in base64_containers and key in {"text", "encoding"} else mask_text(key): item
                    if id(value) in base64_containers and key in {"text", "encoding"}
                    else mask_value(item)
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [mask_value(item) for item in value]
            return value

        redacted_serialized_har = json.dumps(mask_value(har))
    else:
        string_redact = _secret_text_redactor(
            secret_values, digits_match_anywhere=True, placeholder_ids=placeholder_ids
        )
        # A short saved number in a size header can be the size.
        size_redact = _secret_text_redactor(
            [text for text in secret_values if text not in saved_values or len(text) >= MIN_UNANCHORED_SECRET_LENGTH],
            digits_match_anywhere=True,
        )
        # The serialized pass below is for a secret spanning keys and values. An all-digit secret or a JSON word cannot
        # span them, and the first could match inside an escape such as \u5482, so they are left out.
        span_values = [value for value in {*secret_values} - _JSON_WORDS if not (value.isascii() and value.isdigit())]
        try:
            walked = _redact_json_strings(har, string_redact, size_redact or str) if string_redact else har
        except RecursionError:
            # Too deep for the walk: the serialized pass takes every secret on the word boundary, as it did before.
            walked, span_values = har, list(secret_values)
        serialized = json.dumps(walked).encode()
        if multi_field_totp:
            serialized = redact_multi_field_totp_artifact_bytes(serialized, placeholder_ids)
        redacted_serialized_har = redact_secrets_from_text(
            serialized.decode(), span_values, placeholder_ids=placeholder_ids
        )
    if redacted_serialized_har == original_serialized_har and not numbers_replaced:
        return har_data
    return redacted_serialized_har.encode()


def _redact_json_strings(
    value: Any, redact: Callable[[str], str], redact_size: Callable[[str], str], *, in_headers: bool = False
) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        size_key = "value" if in_headers and _is_size_header(value) else None
        return {
            redact(key): redact_size(item)
            if key == size_key
            else _redact_json_strings(item, redact, redact_size, in_headers=key == "headers")
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_strings(item, redact, redact_size, in_headers=in_headers) for item in value]
    return value


def redact_console_log_bytes(
    log_data: bytes, secret_values: Collection[str], *, placeholder_ids: Collection[str] = ()
) -> bytes:
    return redact_secrets_from_bytes(log_data, secret_values, placeholder_ids=placeholder_ids)


def _pattern_scrub_har_text(text: str) -> str:
    """Name-based HAR scrub for text that does not parse as JSON; errs toward removing values."""
    text = _SENSITIVE_NAME_VALUE_PAIR_SCRUB.scrub(text)
    text = _NAMED_FORM_VALUE_SCRUB.scrub(text)
    text = _redact_credential_shapes_in_text(text)
    parts: list[str] = []
    position = 0
    while (start := _COOKIES_ARRAY_START_RE.search(text, position)) is not None:
        end = len(text)
        depth = 1
        for token in _JSON_ARRAY_TOKEN_RE.finditer(text, start.end()):
            if token.group() == "[":
                depth += 1
            elif token.group() == "]":
                depth -= 1
                if depth == 0:
                    end = token.start()
                    break
        parts.append(text[position : start.end()])
        parts.append(
            _JSON_VALUE_FIELD_RE.sub(lambda m: m.group(1) + REDACTED_SECRET_PLACEHOLDER, text[start.end() : end])
        )
        position = end
    parts.append(text[position:])
    return "".join(parts)


@dataclasses.dataclass
class _HarRedactionState:
    secret_values: Collection[str]
    multi_field_totp: bool
    placeholder_ids: Collection[str]
    saved_value_scrub: _SavedValueScrub | None
    count: int = 0
    # Ordinals, never a hash of the token: distinct tokens stay distinct URLs, equal tokens stay equal.
    path_placeholders: dict[str, str] = dataclasses.field(default_factory=dict)


_HAR_REDACTION_STATE: contextvars.ContextVar[_HarRedactionState | None] = contextvars.ContextVar(
    "har_redaction_state", default=None
)


def _without_saved_values(field: str) -> str:
    state = _HAR_REDACTION_STATE.get()
    return field if state is None or state.saved_value_scrub is None else state.saved_value_scrub.scrub(field)


def _is_credential(field: str) -> bool:
    return has_credential_shape(field) or _without_saved_values(field) != field


def _pattern_scrub_urlencoded(text: str, pattern: _NamedValueScrub) -> str:
    state = _HAR_REDACTION_STATE.get()
    if state is None:
        LOG.warning("Urlencoded HAR value did not parse; storing it with a pattern scrub", artifact_type="har")
    else:
        state.count += 1
        # Exact values go first: the name pattern stops at a space or quote and would split a registered value.
        text = redact_secrets_from_bytes(
            text.encode(),
            state.secret_values,
            multi_field_totp=state.multi_field_totp,
            digits_match_anywhere=True,
            placeholder_ids=state.placeholder_ids,
        ).decode()
        if state.saved_value_scrub is not None:
            text = state.saved_value_scrub.scrub_in_pieces(text)
    return pattern.scrub(text)


def _redact_headers(headers: Any) -> None:
    if not isinstance(headers, list):
        return
    for header in headers:
        if not isinstance(header, dict):
            continue
        name = header.get("name")
        if not isinstance(name, str):
            continue
        normalized = _normalized_name(name)
        value = header.get("value")
        if _is_sensitive_header_name(name):
            if value != REDACTED_SECRET_PLACEHOLDER:
                header["value"] = REDACTED_SECRET_PLACEHOLDER
        elif not isinstance(value, str):
            continue
        elif normalized in _URL_HEADER_NAMES:
            header["value"] = _scrub_url(value)
        elif has_credential_shape(value):
            header["value"] = REDACTED_SECRET_PLACEHOLDER
        elif not _is_size_header(header):
            header["value"] = _without_saved_values(value)


def _is_size_header(header: Mapping[str, Any]) -> bool:
    name, value = header.get("name"), header.get("value")
    if not isinstance(name, str) or not isinstance(value, str):
        return False
    return name.lower().split("-")[-1] in _SIZE_HEADER_LAST_WORDS and value.isdigit()


def _scrub_saved_values_in_pair(pair: dict[str, Any]) -> None:
    for key in ("name", "value"):
        if isinstance(pair.get(key), str):
            pair[key] = _without_saved_values(pair[key])


def _is_sensitive_pair(name: Any, value: Any, normalized_names: frozenset[str]) -> bool:
    if value == REDACTED_SECRET_PLACEHOLDER:
        return False
    if isinstance(name, str) and _is_sensitive_name(name, normalized_names):
        return not _is_bare_credential_name(name, value)
    return isinstance(value, str) and has_credential_shape(value)


def _is_bare_credential_name(name: Any, value: Any) -> bool:
    """A blank-valued pair is often a bare token parsed as a name (`?<jwt>`), so the name is what gets replaced."""
    return value == "" and isinstance(name, str) and has_credential_shape(name)


def _redact_query_string(query_string: Any) -> None:
    if not isinstance(query_string, list):
        return
    for query_param in query_string:
        if not isinstance(query_param, dict):
            continue
        if _is_sensitive_pair(query_param.get("name"), query_param.get("value"), _NORMALIZED_QUERY_PARAM_NAMES):
            query_param["value"] = REDACTED_SECRET_PLACEHOLDER
        elif _is_bare_credential_name(query_param.get("name"), query_param.get("value")):
            query_param["name"] = REDACTED_SECRET_PLACEHOLDER
        _scrub_saved_values_in_pair(query_param)


def _is_cut_json(params: list[Any]) -> bool:
    """Whether a JSON body posted under a form mime type was cut at a `&` or `=` inside it."""
    start = params[0].get("name") if params and isinstance(params[0], dict) else None
    return (
        isinstance(start, str)
        and start != REDACTED_SECRET_PLACEHOLDER
        and _looks_like_json(start)
        and _scrub_json_text(start) is None
    )


def _redact_form_fields(params: Any) -> None:
    if not isinstance(params, list):
        return
    if _is_cut_json(params):
        # The cut can go through a secret, and no field holds all of it then.
        for field in params:
            if isinstance(field, dict):
                field.update({key: REDACTED_SECRET_PLACEHOLDER for key in ("name", "value") if field.get(key)})
        return
    for field in params:
        if not isinstance(field, dict):
            continue
        if _is_sensitive_pair(field.get("name"), field.get("value"), _NORMALIZED_FORM_FIELD_NAMES):
            field["value"] = REDACTED_SECRET_PLACEHOLDER
        # A JSON body posted under a form mime type is parsed into one param whose name is the whole body.
        for key in ("name", "value"):
            if isinstance(field.get(key), str) and _looks_like_json(field[key]):
                field[key] = _scrub_json_text(field[key]) or REDACTED_SECRET_PLACEHOLDER
        if _is_bare_credential_name(field.get("name"), field.get("value")):
            field["name"] = REDACTED_SECRET_PLACEHOLDER
        _scrub_saved_values_in_pair(field)


def _redact_named_urlencoded_values(text: str, normalized_names: frozenset[str], fallback: _NamedValueScrub) -> str:
    try:
        pairs = urllib.parse.parse_qsl(text, keep_blank_values=True)
    except Exception:
        return _pattern_scrub_urlencoded(text, fallback)

    redacted_pairs: list[tuple[str, str]] = []
    for name, value in pairs:
        if _is_sensitive_pair(name, value, normalized_names):
            value = REDACTED_SECRET_PLACEHOLDER
        elif _is_bare_credential_name(name, value):
            name = REDACTED_SECRET_PLACEHOLDER
        redacted_pairs.append((_without_saved_values(name), _without_saved_values(value)))
    if redacted_pairs == pairs:
        return text
    try:
        return urllib.parse.urlencode(redacted_pairs, safe="[]")
    except Exception:
        return _pattern_scrub_urlencoded(text, fallback)


def _scrub_path_piece(piece: str) -> str:
    """A credential stem keeps its extension (`<hex>.js` stays a `.js`); otherwise the whole raw piece is replaced."""
    extension = _TRAILING_EXTENSION_RE.search(piece)
    if extension and _is_credential(piece[: extension.start()]):
        return _path_placeholder(piece[: extension.start()]) + extension.group()
    if _is_credential(piece):
        return _path_placeholder(piece)
    return piece


def _path_placeholder(token: str) -> str:
    state = _HAR_REDACTION_STATE.get()
    if state is None:
        return _PATH_SEGMENT_PLACEHOLDER
    key = percent_decoded(token)
    if key not in state.path_placeholders:
        state.path_placeholders[key] = f"{_PATH_SEGMENT_PLACEHOLDER}_{len(state.path_placeholders) + 1}"
    return state.path_placeholders[key]


def _scrub_url_path(path: str) -> str:
    segments: list[str] = []
    for segment in path.split("/"):
        if ";" in segment and _without_saved_values(segment) != segment:
            segments.append(_path_placeholder(segment))
            continue
        head, *matrix_params = segment.split(";")
        pieces = [_scrub_path_piece(head)]
        for param in matrix_params:
            name, separator, value = param.partition("=")
            if not separator:
                pieces.append(_scrub_path_piece(param))
            elif not _PATH_PLACEHOLDER_RE.fullmatch(value) and (
                _is_sensitive_pair(name, value, _NORMALIZED_QUERY_PARAM_NAMES) or _is_credential(value)
            ):
                pieces.append(f"{name}={_path_placeholder(value)}")
            else:
                pieces.append(param)
        segments.append(";".join(pieces))
    return "/".join(segments)


def _scrub_url_query(query: str) -> str:
    return _redact_named_urlencoded_values(query, _NORMALIZED_QUERY_PARAM_NAMES, _NAMED_QUERY_VALUE_SCRUB)


def _scrub_url_fragment(fragment: str) -> str:
    route, separator, params = fragment.partition("?")
    if separator:
        return f"{_scrub_url_path(route)}?{_scrub_url_query(params)}"
    equals = fragment.find("=")
    if equals < 0:
        return _scrub_url_path(fragment)
    # A route such as `#/cb/access_token=...` carries its params after the last `/` before the first `=`.
    slash = fragment.rfind("/", 0, equals)
    route, params = fragment[: slash + 1], fragment[slash + 1 :]
    return _scrub_url_path(route) + _scrub_url_query(params)


def _scrub_userinfo(netloc: str) -> str:
    """The whole userinfo goes, since a token can occupy the username; the host stays, and the bracket-free
    placeholder keeps the authority parseable."""
    userinfo, at, host = netloc.rpartition("@")
    if not at or not userinfo or userinfo == _PATH_SEGMENT_PLACEHOLDER:
        return netloc
    return f"{_PATH_SEGMENT_PLACEHOLDER}@{host}"


def _scrub_url(url: str) -> str:
    """Scrubs request.url, redirectURL and the Referer, Location, Content-Location and `:path` headers alike, so a
    redirect target still equals its request."""
    try:
        split_url = urllib.parse.urlsplit(url)
    except Exception:
        return _redact_credential_shapes_in_text(_pattern_scrub_urlencoded(url, _NAMED_QUERY_VALUE_SCRUB))
    netloc = _scrub_userinfo(split_url.netloc)
    path = _scrub_url_path(split_url.path)
    query = _scrub_url_query(split_url.query)
    fragment = _scrub_url_fragment(split_url.fragment)
    if (netloc, path, query, fragment) == (split_url.netloc, split_url.path, split_url.query, split_url.fragment):
        return url
    try:
        return urllib.parse.urlunsplit((split_url.scheme, netloc, path, query, fragment))
    except Exception:
        return _redact_credential_shapes_in_text(_pattern_scrub_urlencoded(url, _NAMED_QUERY_VALUE_SCRUB))


def _looks_like_json(text: str) -> bool:
    return text.lstrip(_JSON_TEXT_LEADING_CHARS).startswith(("{", "["))


def _scrub_json_value(node: Any, under_sensitive_key: bool) -> tuple[Any, bool]:
    if isinstance(node, dict):
        changed = False
        scrubbed: dict[str, Any] = {}
        for key, value in node.items():
            sensitive = under_sensitive_key or _is_sensitive_name(key, _NORMALIZED_FORM_FIELD_NAMES)
            scrubbed[key], value_changed = _scrub_json_value(value, sensitive)
            changed = changed or value_changed
        return scrubbed, changed
    if isinstance(node, list):
        items = [_scrub_json_value(item, under_sensitive_key) for item in node]
        return [item for item, _ in items], any(item_changed for _, item_changed in items)
    if isinstance(node, str):
        if node != REDACTED_SECRET_PLACEHOLDER and (under_sensitive_key or has_credential_shape(node)):
            return REDACTED_SECRET_PLACEHOLDER, True
        return node, False
    if under_sensitive_key and isinstance(node, (int, float)) and not isinstance(node, bool):
        return REDACTED_SECRET_PLACEHOLDER, True
    return node, False


def _scrub_json_text(text: str) -> str | None:
    """The scrubbed text, or None when it does not parse: a caller withholds what it cannot scrub."""
    duplicate_keys = False

    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicate_keys
        duplicate_keys = duplicate_keys or len({key for key, _ in pairs}) != len(pairs)
        return dict(pairs)

    try:
        body, changed = _scrub_json_value(json.loads(text.lstrip("﻿"), object_pairs_hook=pairs_hook), False)
    except (ValueError, RecursionError):
        return None
    # A duplicate key's earlier value is dropped by parsing, so the text is rewritten even when nothing else changed.
    if changed or duplicate_keys:
        return json.dumps(body, ensure_ascii=False)
    return text


def _scrubbed_body_text(mime_type: Any, text: str) -> str | None:
    """The scrubbed body, or None when no parser reads all of it."""
    if not text:
        return text
    mime = mime_type.lower() if isinstance(mime_type, str) else ""
    # Urlencoded text is read first: its scrub can start the text with the `[REDACTED_SECRET]` name, which would look
    # like JSON on the next pass.
    if "application/x-www-form-urlencoded" in mime:
        # The trailing line break is scrubbed apart: kept on the last value, it defeats whole-value shape matching.
        core = text.rstrip("\r\n")
        if not _NOT_URLENCODED_RE.search(core):
            scrubbed = _redact_named_urlencoded_values(core, _NORMALIZED_FORM_FIELD_NAMES, _NAMED_FORM_VALUE_SCRUB)
            return scrubbed + text[len(core) :]
    if "json" in mime or _looks_like_json(text):
        scrubbed_json = _scrub_json_text(text)
        return None if scrubbed_json is None else _without_saved_values(scrubbed_json)
    return None


def _strict_base64_text(text: str) -> str | None:
    if len(text) > _MAX_BASE64_POST_DATA_CHARS:
        return None
    try:
        return base64.b64decode(text, validate=True).decode("utf-8")
    except ValueError:
        return None


def _redact_post_data_text(post_data: dict[str, Any]) -> None:
    """Keeps a request body only when it is empty, JSON that parses, or plain urlencoded text, scrubbed; anything
    else is withheld."""
    text = post_data.get("text")
    if text is None or text == "":
        return
    if text == REDACTED_SECRET_PLACEHOLDER:
        post_data.pop("encoding", None)
        return
    if not isinstance(text, str):
        post_data.pop("encoding", None)
        post_data["text"] = REDACTED_SECRET_PLACEHOLDER
        return
    encoded = post_data.get("encoding") == "base64"
    decoded = _strict_base64_text(text) if encoded else text
    scrubbed = _scrubbed_body_text(post_data.get("mimeType"), decoded) if decoded is not None else None
    if scrubbed is None:
        post_data.pop("encoding", None)
        post_data["text"] = REDACTED_SECRET_PLACEHOLDER
    elif scrubbed != decoded:
        post_data["text"] = base64.b64encode(scrubbed.encode()).decode() if encoded else scrubbed


def _iter_jwt_and_auth_scheme_spans(
    text: str, *, scheme_token_needs_digit: bool = False, line_start_is_value: bool = False
) -> Iterator[tuple[int, int]]:
    for match in iter_jwt_runs(text):
        yield match.span()
    for match in iter_auth_scheme_credentials(text, line_start_is_value=line_start_is_value):
        if match.group("digest"):
            value = _DIGEST_RESPONSE_VALUE_RE.match(text, match.end())
            yield match.end(), value.end() if value else match.end()
        elif (token := match.group("token")) is not None:
            if not scheme_token_needs_digit or any(char.isdigit() for char in token):
                yield match.span("token")
        else:
            yield match.span("basic")


# A span is packed as `start << 32 | end` in an `array("q")`, 8 bytes each, so a text dense with credentials holds no
# tuple per span. Packed spans sort by start, then end.
_SPAN_END_MASK = (1 << 32) - 1


def _packed_spans(spans: Iterable[tuple[int, int]]) -> array:
    return array("q", (start << 32 | end for start, end in spans))


def _sorted_ints(values: array, *, unique: bool = False) -> array:
    # Every scanner yields its spans in order, so the values are a few ascending runs, merged without a list of them.
    runs: list[memoryview] = []
    view = memoryview(values)
    run_start = 0
    repeated = False
    for index in range(1, len(values)):
        if values[index] < values[index - 1]:
            runs.append(view[run_start:index])
            run_start = index
        elif values[index] == values[index - 1]:
            repeated = True
    if not runs and not (unique and repeated):
        return values
    runs.append(view[run_start:])
    merged = heapq.merge(*runs)
    return array("q", (value for value, _ in itertools.groupby(merged)) if unique else merged)


def _span_union(spans: array) -> array:
    """Sorted spans merged where they overlap or touch: the same characters, in disjoint spans whose ends are sorted
    too, so one array answers whether any span overlaps a range."""
    union = array("q")
    for span in spans:
        if union and span >> 32 <= union[-1] & _SPAN_END_MASK:
            if span & _SPAN_END_MASK > union[-1] & _SPAN_END_MASK:
                union[-1] = union[-1] >> 32 << 32 | span & _SPAN_END_MASK
        else:
            union.append(span)
    return union


def _overlaps(union: array, start: int, end: int) -> bool:
    return bisect.bisect_left(union, end, key=_span_start) > bisect.bisect_right(union, start, key=_span_end)


def _span_start(span: int) -> int:
    return span >> 32


def _span_end(span: int) -> int:
    return span & _SPAN_END_MASK


def replace_spans(text: str, spans: Iterable[tuple[int, int]], saved_values: Collection[str] = ()) -> str:
    """Spans that overlap get one placeholder, and a saved value that a span cuts goes with it."""
    replaced = _sorted_ints(_packed_spans(spans))
    if replaced and saved_values:
        replaced = _with_saved_values_they_cut(text, replaced, saved_values, ())
    return _replace_packed_spans(text, replaced)


def every_match(pattern: re.Pattern[str], text: str, start: int = 0) -> Iterator[re.Match[str]]:
    """Like `finditer`, with the matches that start inside another match."""
    match = pattern.search(text, start)
    while match is not None:
        yield match
        match = pattern.search(text, match.start() + 1)


def redact_every_match(
    text: str,
    secret_values: Collection[str],
    other_spans: Iterable[tuple[int, int]],
    placeholder_ids: Collection[str] | None,
    address_spans: Callable[[str], Iterable[tuple[int, int]]] | None,
) -> str:
    """For values that do not know each other, so one can stand inside or across another. All are looked up in the text
    as it came: what is left of a value after another one was replaced would no longer be found. For the same reason the
    credential shapes go with them, unless ``placeholder_ids`` is None, and what ``address_spans`` finds.
    ``other_spans`` are where the values stand that are not in ``secret_values``."""
    # The matcher tries every form at every position, so it gets only the forms that the text holds.
    forms = {form for value in secret_values for form in expand_secret_encodings(value) if form and form in text}
    matches = _packed_spans(other_spans)
    if forms:
        found_forms = every_match(_compiled_secret_pattern(frozenset(forms)), text)
        matches += _packed_spans(match.span() for match in found_forms)
    # These also match a value that a URL holds only partly encoded, or after an escape such as `%20`.
    alone = _packed_spans(_saved_value_spans(text, _saved_value_patterns(frozenset(secret_values))))
    replaced = _sorted_ints(matches if address_spans is None else matches + alone)
    found = matches + alone
    # An address and a credential seem to end at a space or a quote, which a value inside them can hold, so both are
    # also looked up with the placeholders in place.
    scrubbed = _replace_packed_spans(text, replaced)
    with_placeholders = [scrubbed]
    if address_spans is not None:
        found += _packed_spans(address_spans(text))
        if replaced:
            found += _spans_before(_packed_spans(address_spans(scrubbed)), replaced)
        # The "[" of a placeholder can look like the start of a list, and a word like a part of a name that follows it,
        # so each finds what the other one misses.
        with_placeholders.append(scrubbed.replace(REDACTED_SECRET_PLACEHOLDER, _WORD_LIKE_PLACEHOLDER))
    if found and placeholder_ids is not None:
        with scan_budget(len(text) + len(with_placeholders) * len(scrubbed)):
            found += _credential_shape_spans(text, placeholder_ids)
            if replaced:
                for seen in with_placeholders:
                    found += _spans_before(_credential_shape_spans(seen, placeholder_ids), replaced)
    found = _sorted_ints(found)
    if address_spans is not None and found and secret_values:
        found = _with_saved_values_they_cut(text, found, secret_values, placeholder_ids or ())
    return _replace_packed_spans(text, found)


def _spans_before(spans: array, replaced: array) -> array:
    """Where the spans of a text were before the sorted ``replaced`` spans in it became placeholders."""
    placeholder_ends, value_ends = array("q", [0]), array("q", [0])
    for start, end in ((_span_start(span), _span_end(span)) for span in replaced):
        if start < value_ends[-1]:
            value_ends[-1] = max(value_ends[-1], end)
        else:
            placeholder_ends.append(placeholder_ends[-1] + start - value_ends[-1] + len(REDACTED_SECRET_PLACEHOLDER))
            value_ends.append(end)
    value_ends.append(_SPAN_END_MASK)

    def before(position: int) -> int:
        index = bisect.bisect_right(placeholder_ends, position) - 1
        # A placeholder can be longer than its value.
        return min(value_ends[index] + position - placeholder_ends[index], value_ends[index + 1])

    return _packed_spans((before(_span_start(span)), before(_span_end(span))) for span in spans)


def _replace_packed_spans(text: str, spans: array) -> str:
    if all(span >> 32 == span & _SPAN_END_MASK for span in spans):
        return text
    builder = TextBuilder()
    _add_with_spans_replaced(builder, text, spans)
    return builder.build()


def _mask_packed_spans(text: str, spans: array) -> str:
    characters = list(text)
    for span in spans:
        start, end = _span_start(span), _span_end(span)
        characters[start:end] = SECRET_MASK * (end - start)
    return "".join(characters)


def _add_with_spans_replaced(
    builder: TextBuilder, text: str, spans: Iterable[int], encode: Callable[[str], str] | None = None
) -> None:
    """Adds ``text`` with each sorted span replaced by the placeholder, every piece passed through ``encode``."""
    position = 0
    for span in spans:
        start, end = span >> 32, span & _SPAN_END_MASK
        if end <= position or start == end:
            continue
        if start < position:
            # An overlapping span extends the placeholder already written rather than adding a second one.
            position = max(position, end)
            continue
        _add_encoded_slice(builder, text, position, start, encode)
        builder.add(REDACTED_SECRET_PLACEHOLDER)
        position = end
    _add_encoded_slice(builder, text, position, len(text), encode)


def _add_encoded_slice(
    builder: TextBuilder, text: str, start: int, end: int, encode: Callable[[str], str] | None
) -> None:
    if encode is None:
        builder.add_slice(text, start, end)
        return
    for chunk_start in range(start, end, TEXT_BUILDER_SLICE_CHARS):
        builder.add(encode(text[chunk_start : min(end, chunk_start + TEXT_BUILDER_SLICE_CHARS)]))


def _json_string_body(text: str) -> str:
    # Escaping is per character, so the bodies of the pieces of a string join into the body of the whole string.
    return json.encoder.encode_basestring(text)[1:-1]


def _redact_credential_shapes_in_text(text: str) -> str:
    spans = _packed_spans(_iter_jwt_and_auth_scheme_spans(text))
    spans += _packed_spans(
        match.span() for match in _DELIMITED_HEX_VALUE_RE.finditer(text) if is_hex_credential(match.group())
    )
    return _replace_packed_spans(text, _sorted_ints(spans))


def _spans_outside_placeholders(text: str, spans: array, placeholder_ids: Collection[str]) -> array:
    exempt_ids = frozenset(token for token in placeholder_ids if token)
    if not exempt_ids:
        return spans
    kept_starts, kept_ends = array("q"), array("q")
    for match in _compiled_placeholder_id_pattern(exempt_ids).finditer(text):
        kept_starts.append(match.start())
        kept_ends.append(match.end())
    pieces = array("q")
    for span in spans:
        start, end = span >> 32, span & _SPAN_END_MASK
        index = bisect.bisect_right(kept_ends, start)
        while index < len(kept_starts) and kept_starts[index] < end:
            if kept_starts[index] > start:
                pieces.append(start << 32 | kept_starts[index])
            start = max(start, kept_ends[index])
            index += 1
        if start < end:
            pieces.append(start << 32 | end)
    return pieces


def _credential_shape_spans(text: str, placeholder_ids: Collection[str]) -> array:
    check_scan_budget()
    # Hex runs are left to the HAR scrub: in a page they are mostly asset hashes and commit ids.
    scan_text = artifact_scan_text(text)
    spans = _packed_spans(
        _iter_jwt_and_auth_scheme_spans(scan_text, scheme_token_needs_digit=True, line_start_is_value=True)
    )
    del scan_text
    spans += _packed_spans(iter_artifact_credential_spans(text))
    return _spans_outside_placeholders(text, spans, placeholder_ids) if spans else spans


def _credential_spans_around(text: str, values: array, placeholder_ids: Collection[str]) -> array:
    """The sorted spans of the credentials in the text, also of those that hold one of the values at the sorted spans
    ``values``: like `redact_every_match`, it also looks at the text with placeholders in their place."""
    found = _credential_shape_spans(text, placeholder_ids)
    seen = _replace_packed_spans(text, values)
    if values:
        if _is_json_text(text):
            # On one line, as the indentation of the JSON text says nothing about the lines that a string of it holds.
            seen = seen.replace("\n", " ").replace("\r", " ")
        found += _spans_before(_credential_shape_spans(seen, placeholder_ids), values)
    if REDACTED_SECRET_PLACEHOLDER in seen:
        seen = seen.replace(REDACTED_SECRET_PLACEHOLDER, _WORD_LIKE_PLACEHOLDER)
        found += _spans_before(_credential_shape_spans(seen, placeholder_ids), values)
    # The looks mostly find the same, so each span is kept once.
    return _sorted_ints(found, unique=True)


# Strings and numbers; a number a span covers (`{"pin": 839201}`) is written back as the placeholder string.
_JSON_KEY_FOLLOWS_RE = re.compile(r"\s*:")
_JSON_VALUE_TOKEN_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*+"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')
# Decodes the JSON string starting after a quote at an offset, without copying the token first; typeshed omits it.
_scan_json_string: Callable[[str, int], tuple[str, int]] = json.decoder.scanstring  # type: ignore[attr-defined]
# One escape of a JSON string; a surrogate pair decodes to one character.
_JSON_STRING_ESCAPE_RE = re.compile(
    r"\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", re.S
)


def _decoded_offsets(text: str, token_start: int, token_end: int, offsets: Iterable[int]) -> Iterator[int]:
    """For each ascending offset in a JSON string token of ``text`` (quotes included), the offset in its decoded value
    it falls at; an offset inside an escape falls at the escape's character."""
    content_start, content_end = token_start + 1, token_end - 1
    escapes = _JSON_STRING_ESCAPE_RE.finditer(text, content_start, content_end)
    escape = next(escapes, None)
    shift = 0
    for offset in offsets:
        while escape is not None and escape.end() <= offset:
            shift += escape.end() - escape.start() - 1
            escape = next(escapes, None)
        position = min(offset, content_end)
        if escape is not None and escape.start() < position:
            position = escape.start()
        yield max(0, position - content_start - shift)


def redact_credential_shapes_from_bytes(
    data: bytes,
    *,
    json_document: bool,
    placeholder_ids: Collection[str] = (),
    saved_values: Collection[str] = (),
    input_spans: Callable[[str], Iterable[tuple[int, int]]] | None = None,
) -> bytes:
    """Replace credentials the run never registered (JWTs, auth-scheme and keyword-assigned values, prefixed API keys,
    private keys) with the placeholder. A JSON document is scrubbed string by string, so it stays valid JSON. One of
    ``saved_values``, or of the run's inputs that ``input_spans`` finds in a text, goes with such a credential that cuts
    it, so their own scrubs can come later. Raises ScanBudgetExceeded when the scan runs past the budget for the data's
    size."""
    if saved_values:
        # Compiled before the budget starts: for a saved key file this takes longer than the scan.
        _saved_value_patterns(frozenset(saved_values))
        if json_document:
            data = _redact_saved_documents(data, saved_values)
    # The search for the inputs and each of the looks for credentials count.
    looks = 4 if input_spans else 2 if REDACTED_SECRET_PLACEHOLDER.encode() in data else 1
    with scan_budget(len(data) * looks):
        return _redact_credential_shapes(data, json_document, placeholder_ids, saved_values, input_spans)


def _redact_saved_documents(data: bytes, values: Collection[str]) -> bytes:
    """Replaces a saved value that is a whole JSON document where it is an object or a list of a JSON file. A credential
    replaced inside it would make it another document."""
    documents = {value for value in values if _parse_secret_document(value) is not None}
    if not documents:
        return data
    text = data.decode("utf-8-sig", errors="replace")
    if not _json_text_could_hold_secret(text, documents):
        return data
    return _redact_json_document(data, text, _JsonScrub(str, str, _secret_documents(documents, str))) or data


def _spans_by_token(
    text: str, find: Callable[[str], Iterable[tuple[int, int]]], json_levels: int, *, only_tokens: bool = False
) -> array:
    """What ``find`` finds in the strings and numbers of JSON text, in order."""
    found = array("q")
    for token in _JSON_VALUE_TOKEN_RE.finditer(text):
        token_start, token_end = token.span()
        if text[token_start] == '"':
            value = _scan_json_string(text, token_start + 1)[0]
            spans = _spans_in_text(value, find, json_levels, only_tokens=only_tokens)
            found += _encoded_spans(text, token_start, token_end, spans)
        else:
            found += _packed_spans((token_start + start, token_start + end) for start, end in find(token[0]))
    return found


def _spans_in_text(
    text: str,
    find: Callable[[str], Iterable[tuple[int, int]]] | None,
    json_levels: int,
    *,
    only_tokens: bool = False,
) -> array:
    """What ``find`` finds in the text and, down to ``json_levels``, in the strings and numbers of JSON text, in order.
    With ``only_tokens`` JSON text is not searched as it stands, where a match can reach over the end of a string."""
    if find is None:
        return array("q")
    is_json = json_levels > 0 and _is_json_text(text)
    found = array("q") if is_json and only_tokens else _packed_spans(find(text))
    if is_json:
        found += _spans_by_token(text, find, json_levels - 1, only_tokens=only_tokens)
    return _sorted_ints(found, unique=True)


def _encoded_spans(text: str, token_start: int, token_end: int, spans: array) -> array:
    """The reverse of `_decoded_offsets`: where the spans of a decoded JSON string stand in ``text``."""
    if not spans:
        return spans
    # Where the character of each escape stands in the decoded string, and how much longer the text is up to there.
    places, longer = array("q"), array("q", [token_start + 1])
    for escape in _JSON_STRING_ESCAPE_RE.finditer(text, token_start + 1, token_end - 1):
        places.append(escape.start() - longer[-1])
        longer.append(escape.end() - places[-1] - 1)

    def encoded(place: int) -> int:
        return place + longer[bisect.bisect_left(places, place)]

    return _packed_spans((encoded(_span_start(span)), encoded(_span_end(span))) for span in spans)


def _with_saved_values_they_cut(
    text: str,
    spans: array,
    saved_values: Collection[str],
    placeholder_ids: Collection[str],
    *,
    inputs: array | None = None,
    json_levels: int = 0,
) -> array:
    """The sorted spans, and each saved value and each of ``inputs`` that one of them cuts: what is left of it would no
    longer be found."""
    found = array("q", inputs or ())
    if saved_values:
        patterns = _saved_value_patterns(frozenset(saved_values))
        find = functools.partial(_saved_value_spans, patterns=patterns, inside_words=True)
        found += _spans_in_text(text, find, json_levels, only_tokens=True)
    found = _sorted_ints(found)
    union, cut = _span_union(spans), array("q")
    # Values that overlap each other go together.
    for value in _span_union(found):
        start, end = value >> 32, value & _SPAN_END_MASK
        # A credential can end on the backslash of a written line break, whose letter then seems to touch the value.
        line_break = text[max(start - 2, 0) : start] in ("\\n", "\\r")
        if _overlaps(union, start - 2 * line_break, end):
            cut.append(value)
    return _sorted_ints(spans + _spans_outside_placeholders(text, cut, placeholder_ids))


def _redact_credential_shapes(
    data: bytes,
    json_document: bool,
    placeholder_ids: Collection[str],
    saved_values: Collection[str],
    input_spans: Callable[[str], Iterable[tuple[int, int]]] | None,
) -> bytes:
    text = data.decode("utf-8", errors="replace")
    if input_spans and json_document and _parses_as_json(text):
        inputs = _spans_by_token(text, input_spans, _MAX_NESTED_JSON_TEXT_DEPTH)
    else:
        inputs = _spans_in_text(text, input_spans, 0)
    spans = _credential_spans_around(text, inputs, placeholder_ids)
    if not spans:
        return data
    if json_document and _parses_as_json(text):
        within = _sorted_ints(array("q", _spans_within_one_value(text, spans)), unique=True)
        touched = _span_union(spans)
        del spans, inputs
        builder = _json_with_strings_scrubbed(text, touched, within, placeholder_ids, saved_values, input_spans)
        del touched, within
        return _encode_json_text(text if builder is None else builder.build())
    if saved_values or inputs:
        spans = _with_saved_values_they_cut(text, spans, saved_values, placeholder_ids, inputs=inputs)
    return _replace_packed_spans(text, spans).encode()


def _parses_as_json(text: str) -> bool:
    try:
        json.loads(text.removeprefix("\ufeff"))
    except (ValueError, RecursionError):
        return False
    return True


def _is_json_text(text: str) -> bool:
    return _looks_like_json(text) and _parses_as_json(text.lstrip(_JSON_TEXT_LEADING_CHARS))


def _spans_within_one_value(text: str, spans: array) -> Iterator[int]:
    # Every string a span of the whole text touches is scanned again on its own, so a span of the whole text counts
    # only inside one string value: one that runs past its string is cut at the closing quote. A private key whose lines
    # are separate strings is the one shape read across them. ``spans`` is sorted, so the tokens are read once.
    tokens = _JSON_VALUE_TOKEN_RE.finditer(text)
    token: re.Match[str] | None = None
    upcoming = next(tokens, None)
    for span in spans:
        start, end = span >> 32, span & _SPAN_END_MASK
        if is_private_key_block(text, start, end):
            yield span
            continue
        while upcoming is not None and upcoming.start() <= start:
            token, upcoming = upcoming, next(tokens, None)
        if token is None:
            continue
        token_start, token_end = token.span()
        # Inside a string value's quotes, or the whole of a number; a member name gets only its own rescan.
        if text[token_start] == '"':
            if token_start < start < token_end - 1 and not _JSON_KEY_FOLLOWS_RE.match(text, token_end):
                yield start << 32 | min(end, token_end - 1)
        elif end <= token_end:
            yield span


def _json_with_strings_scrubbed(
    text: str,
    touched: array,
    spans: array,
    placeholder_ids: Collection[str],
    saved_values: Collection[str],
    input_spans: Callable[[str], Iterable[tuple[int, int]]] | None,
) -> TextBuilder | None:
    """The text with its scrubbed strings, still in pieces so the caller can free the spans before joining them; None
    when no string changes. ``touched`` is the union of the spans found in the whole text; ``spans`` are those that
    count inside one value."""
    # The union of ``spans``, built once a number is touched, as few documents need it.
    covering = array("q")
    # A private key whose lines are separate strings crosses from one string into the next; every string value it reaches
    # is withheld whole. Any other span was cut to one string above. Merged once into disjoint intervals, so each string
    # finds the one that can reach it by bisect.
    crossing_starts, crossing_ends = array("q"), array("q")
    for span in spans:
        start, end = span >> 32, span & _SPAN_END_MASK
        if text.find('"', start, end) < 0 or not is_private_key_block(text, start, end):
            continue
        if crossing_ends and start <= crossing_ends[-1]:
            crossing_ends[-1] = max(crossing_ends[-1], end)
        else:
            crossing_starts.append(start)
            crossing_ends.append(end)

    def crossed(token_start: int, token_end: int) -> bool:
        # The last interval starting before the string's end may lie inside it; the one before may cross in.
        last = bisect.bisect_left(crossing_starts, token_end) - 1
        return any(
            crossing_ends[index] > token_start
            and (crossing_starts[index] < token_start or crossing_ends[index] > token_end)
            for index in (last, last - 1)
            if index >= 0
        ) and not _JSON_KEY_FOLLOWS_RE.match(text, token_end)

    def scrubbed_token(token_start: int, token_end: int) -> str | tuple[str, Iterable[int]] | None:
        # A string scanned again comes back as its value and spans, written below without a copy of the whole string.
        # Only a string that a span found in the raw text overlaps is decoded and scanned again.
        if not _overlaps(touched, token_start, token_end):
            return None
        if text[token_start] != '"':
            if not covering:
                covering.extend(_span_union(spans))
            return json.dumps(REDACTED_SECRET_PLACEHOLDER) if _overlaps(covering, token_start, token_end) else None
        value = _scan_json_string(text, token_start + 1)[0]
        inputs = _spans_in_text(value, input_spans, _MAX_NESTED_JSON_TEXT_DEPTH)
        value_spans = _credential_spans_around(value, inputs, placeholder_ids)
        first = bisect.bisect_right(spans, token_start, key=_span_start)
        inside = range(first, bisect.bisect_left(spans, token_end - 1, key=_span_start))
        inside_ends = array("q", (end for index in inside if (end := spans[index] & _SPAN_END_MASK) < token_end))
        if value_spans:
            # The rescan and the spans the whole text found inside this string both apply, so a value whose keyword
            # sits outside the string (`"Cookie": "sid=..."`) is scrubbed as in text mode. Starts and ends map through
            # the escapes in two ordered passes; paired in order they cover the same characters as the spans did.
            inside_starts = (spans[index] >> 32 for index in inside if spans[index] & _SPAN_END_MASK < token_end)
            mapped = (
                start << 32 | end
                for start, end in zip(
                    _decoded_offsets(text, token_start, token_end, inside_starts),
                    _decoded_offsets(text, token_start, token_end, _sorted_ints(inside_ends)),
                )
            )
            merged = heapq.merge(value_spans, mapped)
            if not saved_values and not inputs:
                return value, merged
            return value, _with_saved_values_they_cut(
                value,
                array("q", merged),
                saved_values,
                placeholder_ids,
                inputs=inputs,
                json_levels=_MAX_NESTED_JSON_TEXT_DEPTH,
            )
        # A span wholly inside the string whose keyword sits outside it, as in `"password": "..."`, takes the whole value.
        if inside_ends or crossed(token_start, token_end):
            return json.dumps(REDACTED_SECRET_PLACEHOLDER)
        return None

    builder = TextBuilder()
    position = 0
    for match in _JSON_VALUE_TOKEN_RE.finditer(text):
        if (replacement := scrubbed_token(*match.span())) is None:
            continue
        builder.add_slice(text, position, match.start())
        if isinstance(replacement, str):
            builder.add(replacement)
        else:
            builder.add('"')
            _add_with_spans_replaced(builder, *replacement, _json_string_body)
            builder.add('"')
        del replacement
        position = match.end()
    if not position:
        return None
    builder.add_slice(text, position, len(text))
    return builder


def _redact_cookies(cookies: Any) -> None:
    if not isinstance(cookies, list):
        return
    for cookie in cookies:
        if isinstance(cookie, dict):
            cookie["value"] = REDACTED_SECRET_PLACEHOLDER


def _redact_base64_text(
    container: Any,
    secret_values: Collection[str],
    *,
    multi_field_totp: bool = True,
    placeholder_ids: Collection[str] = (),
) -> None:
    if not isinstance(container, dict):
        return
    if container.get("encoding") != "base64":
        return
    encoded_text = container.get("text")
    if not isinstance(encoded_text, str):
        return
    try:
        decoded_bytes = base64.b64decode(encoded_text, validate=False)
    except Exception:
        redacted_text = redact_secrets_from_bytes(
            encoded_text.encode(),
            secret_values,
            multi_field_totp=multi_field_totp,
            digits_match_anywhere=True,
            placeholder_ids=placeholder_ids,
        ).decode()
        if redacted_text != encoded_text:
            container["text"] = base64.b64encode(redacted_text.encode()).decode()
        return
    try:
        decoded_text = decoded_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return
    redacted_text = redact_secrets_from_bytes(
        _without_saved_values(decoded_text).encode(),
        secret_values,
        multi_field_totp=multi_field_totp,
        digits_match_anywhere=True,
        placeholder_ids=placeholder_ids,
    ).decode()
    container["text"] = base64.b64encode(redacted_text.encode()).decode()
