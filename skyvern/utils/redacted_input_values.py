"""Loose matching for the values of workflow inputs marked ``redacted``.

The model reads these values; only stored copies, logs and the screen are covered, so this errs toward too much.
"""

import base64
import calendar
import functools
import html
import itertools
import json
import re
import urllib.parse
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import datetime
from typing import Any

from skyvern.utils.raw_secret_redaction import percent_decoded
from skyvern.utils.secret_redaction import (
    REDACTED_SECRET_PLACEHOLDER,
    every_match,
    replace_spans,
    unused_json_key,
)
from skyvern.utils.strings import page_tree_forms

# ponytail: one regex, so cost grows with the number of values; a token index if runs need more.
MAX_REDACTED_VALUES_PER_RUN = 100
_MIN_VALUE_LENGTH = 2
_MIN_PHONE_DIGITS = 7
_MIN_NAME_WORD_LENGTH = 2
_MAX_NAME_WORDS = 4
# A shorter value stands inside other words and numbers by chance.
_MIN_INNER_LENGTH = 4
# A yes/no input written as text is not personal data, and stored text holds these words as verdicts that are read back.
_NEVER_MATCHED = frozenset({"true", "false"})

_DIGITS_AND_PUNCTUATION_RE = re.compile(r"[\d\s().+\-]+")
# A browser writes a non-breaking space in page HTML as "&nbsp;", and a file name often has "_" for a space. Only one
# "_", because with more a value such as "a _ _ b" could match a line of them in many ways, which takes very long.
_SPACES_RE = re.compile(r"(?:\s|&nbsp;)+", re.IGNORECASE)
_SPACE = rf"(?:{_SPACES_RE.pattern}|_)"
_DIGIT_SEPARATOR = r"(?:[\s().+\-_]|%20|%28|%29|&nbsp;){0,3}"
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%d %B %Y")
_DATE_SEPARATOR = r"(?:[-/._]|%2F)"
_ORDINAL = r"(?:st|nd|rd|th)?"
_NAME_WORD_RE = re.compile(r"[^\W\d_]+(?:['’.\-][^\W\d_]+)*\.?")
# A value can follow a JSON escape or a URL escape, whose last character would read as part of a word, and a
# date can be followed by the "T" of a timestamp.
_START = r"(?:(?<![^\W_])|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))"
_END = r"(?:(?![^\W_])|(?=T\d\d(?::|%3A)))"
# A string in which the text breaks off counts up to the end, else each quote in it would start a new search.
_JSON_STRING_OR_PLACEHOLDER_RE = re.compile(
    rf'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)|{re.escape(REDACTED_SECRET_PLACEHOLDER)}', re.DOTALL
)
# A comment, a script or unescaped page text can hold "<" before any word, so a name that matches a value is kept
# only when it is on one of these lists.
_HTML_TAG_NAMES = frozenset(
    "a abbr address area article aside audio b base bdi bdo big blockquote body br button canvas caption center cite "
    "code col colgroup data datalist dd del details dfn dialog div dl dt em embed fieldset figcaption figure font "
    "footer form frame g h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe image img input ins kbd label legend "
    "li line link main map mark menu meta meter nav noscript object ol optgroup option output p path picture pre "
    "progress q rect rp rt ruby s samp script search section select slot small source span strong style sub summary "
    "sup svg table tbody td template text textarea tfoot th thead time title tr track u ul use var video wbr".split()
)
_HTML_BOOLEAN_ATTRIBUTES = frozenset(
    "allowfullscreen async autofocus autoplay checked controls default defer disabled formnovalidate hidden inert "
    "ismap itemscope loop multiple muted nomodule novalidate open playsinline readonly required reversed "
    "selected".split()
)
# An attribute whose whole value is one of its own keywords says what the element is, so that value is kept.
_HTML_KEYWORD_VALUES = {
    "type": frozenset(
        "button checkbox color date datetime-local email file hidden image month number password radio range reset "
        "search submit tel text time url week".split()
    ),
    "role": frozenset(
        "alert alertdialog button checkbox combobox dialog form grid gridcell link listbox main menu menubar "
        "menuitem menuitemcheckbox menuitemradio navigation none option presentation progressbar radio radiogroup "
        "region row search searchbox slider spinbutton status switch tab table tablist tabpanel textbox toolbar "
        "tooltip tree treeitem".split()
    ),
    "aria-checked": frozenset({"true", "false", "mixed"}),
    "aria-pressed": frozenset({"true", "false", "mixed"}),
}
_ARIA_STATE_VALUES = frozenset({"true", "false"})
# Group 1 is "<" or "</" with the tag's name; group 2 is the rest of the tag. A tag stops at the next "<" outside
# quotes, which also keeps a page full of "a<b" fragments from rescanning to its end each time.
_HTML_TAG_RE = re.compile(r"""(</?[A-Za-z][\w:-]*)(?=[\s/>])((?:"[^"]*"|'[^']*'|[^'"<>])*>)""")
# A name counts as an attribute's only before a quoted value, which is how stored page HTML writes every value.
_HTML_ATTRIBUTE_RE = re.compile(r"""([^\s"'<>/=]+)(?:(\s*=\s*)("[^"]*"|'[^']*'))?""")

# What a recording says about the request itself: a value such as "Post" or a date must not change these.
_HAR_PLAIN_KEYS = frozenset(
    "_failureText _frameref _resourceType expires httpVersion id method name pageref serverIPAddress startedDateTime "
    "version".split()
)
# The browser or the server's software writes these headers, and a "US" or a "10" in them is no value.
_HAR_PLAIN_HEADER_RE = re.compile(
    r":(authority|method|scheme|status)|accept(-encoding|-language)?|date|expires|host|if-(un)?modified-since"
    r"|last-modified|retry-after|sec-(ch|fetch)-[\w-]+|server|user-agent|\w+-mitigated",
    re.IGNORECASE,
)
# ":path" repeats the request's own address, and "" is a header without a name.
_HAR_HIDDEN_HEADERS = frozenset({"", ":path", "cookie", "set-cookie"})
_HAR_DROPPED_KEYS = frozenset({"_webSocketMessages", "encoding"})
_HAR_ADDRESS_KEYS = frozenset({"redirectURL", "url"})
# Without brackets, which a path cannot hold, and not the word that `redact_har_bytes` numbers from 1 as well.
_HAR_ADDRESS_PLACEHOLDER = "REDACTED_INPUT"
# Scheme, "//", host with port, first "/", path, query, fragment. Every text matches as a whole.
_HAR_ADDRESS_RE = re.compile(
    r"((?:https?|wss?):)?(?:(//)(?:[^/?#]*@)?([\w.:\[\]\-]*)(?=[/?#]|\Z))?(/?)([^?#]*)(\?[^#]*)?(#.*)?",
    re.IGNORECASE | re.DOTALL,
)
_HAR_ADDRESS_START_RE = re.compile(r"(?:(?:https?|wss?):)?/", re.IGNORECASE)
# A link with its path as the group. Without a scheme its host needs a dot, so a date such as 3/9/1984 is no link.
_HAR_LINK_RE = re.compile(r"(?:(?:\w+:)?//[^/?#\s]+|[\w\-]+(?:\.[\w\-]+)+(?::\d+)?)/+([^?#]*)(?:[?#].*)?", re.DOTALL)
_HAR_FIELD_NAME_RE = re.compile(r"(?=.*[A-Za-z])[\w.$:\[\]\-]{1,128}")
_HAR_INNER_QUERY_RE = re.compile(r"""([?&][^\s?&#="'<>]*=)[^\s&#"'<>]+""")
# A path part with a space, a comma or a letter beyond ASCII is text that somebody typed, often only its beginning, and
# one with a "=" is a field. A number can be one part of a longer one; a single digit is mostly a step or a version.
_HAR_TYPED_PART_RE = re.compile(r"""[\s+,'"=]|[^\x00-\x7f]|^[\W_]*\d[\W_]*\d[\d\W_]*$""")
_HAR_FIELD_VALUE_RE = re.compile(r"=[^=&]")
_HAR_JSON_RE = re.compile(r"""\{\s*"|\[\s*[\[{"]""")
# In base64, a text that starts with "{" starts with "e", and one that starts with "[" starts with "W". The lookahead
# also finds a start inside the letters after an earlier one, as in "events/eyJ".
_HAR_BASE64_START_RE = re.compile(r"(?<![A-Za-z0-9])(?=([eW][\w+/\-]{7,31}))", re.ASCII)
_HAR_DECODED_JSON_START_RE = re.compile(rb"""\{\s*(?:"|$)|\[\s*(?:["\[{\d\-]|true|false|null|$)""")
# Everything between two words, and the name before a "=".
_HAR_GAP_RE = re.compile(r"(?:^|[;,&?|/\s]+)[\w.$:\[\]\-]*=|[\W_]+")
# Signs that a text can have right behind an address, such as the ":" before the line number of a script.
_SIGNS_AFTER_ADDRESS = r"`'),.;:\]}\\"
# Where an address in a text ends: at its closing quote, also an escaped one, or without a quote at the " line=" or
# " lineNumber=" that the browser engines write behind it, or else before such signs.
_ADDRESS_IN_TEXT_RE = re.compile(
    rf"""(?<![a-z\d+.\-])(?:(?<=(["'])))?[a-z\d+.\-]+://[^\s"<>]*"""
    rf"""(?:(?(1)(?<!\\)(?=\\*\1)|(?= line(?:Number)?=))|(?<![{_SIGNS_AFTER_ADDRESS}]))""",
    re.IGNORECASE,
)
_ADDRESS_LOGIN_RE = re.compile(r"""://([^\s"<>/?#]+)@""")
# In a text, the sign after a number or a "=" can already belong to what follows the address, as in "/4321):failed".
_TYPED_PART_IN_TEXT_RE = re.compile(_HAR_TYPED_PART_RE.pattern + r"|^[\W_]*\d[\W_]*\d[\d\W_]*?[^\w.\-]")
_FIELD_VALUE_IN_TEXT_RE = re.compile(rf"=[^=&{_SIGNS_AFTER_ADDRESS}]")
# A piece of an address and, if it has to go, what its placeholder stands for.
_AddressPiece = tuple[str, tuple[str | int, ...] | None]
_MAX_TEXTS_REMEMBERED = 10_000


def redacted_value_leaves(value: Any) -> Iterator[str]:
    """The strings and numbers inside a run input's value; a dict contributes its values, never its keys."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, (int, float)):
        yield str(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from redacted_value_leaves(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from redacted_value_leaves(item)


def longest_redacted_values(values: Iterable[str]) -> frozenset[str]:
    """At most ``MAX_REDACTED_VALUES_PER_RUN`` of the values, keeping the longest."""
    return frozenset(sorted(set(values), key=lambda value: (-len(value), value))[:MAX_REDACTED_VALUES_PER_RUN])


def _without_outer_spaces(value: str) -> str:
    # As long as "&nbsp;", so every position stays the same.
    spaced = re.sub("&nbsp;", " " * 6, value, flags=re.IGNORECASE)
    return value[len(spaced) - len(spaced.lstrip()) : len(spaced.rstrip())]


def _literal(text: str) -> str:
    return _SPACE.join(re.escape(part) for part in _SPACES_RE.split(text) if part)


def _phone_patterns(value: str) -> Iterable[str]:
    if not _DIGITS_AND_PUNCTUATION_RE.fullmatch(value):
        return
    digits = re.sub(r"\D", "", value)
    if len(digits) < _MIN_PHONE_DIGITS:
        return
    # A US number is written with or without its leading 1, and often with an opening bracket.
    yield r"\(?" + _DIGIT_SEPARATOR.join(digits)
    if len(digits) == 11 and digits[0] == "1":
        yield r"\(?" + _DIGIT_SEPARATOR.join(digits[1:])
    elif len(digits) == 10:
        yield "1" + _DIGIT_SEPARATOR + r"\(?" + _DIGIT_SEPARATOR.join(digits)


def _date_patterns(value: str) -> Iterable[str]:
    for date_format in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(value, date_format)
        except ValueError:
            continue
        year, month, day = parsed.year, f"0?{parsed.month}", f"0?{parsed.day}"
        short_year = f"(?:{year}|{year % 100:02d})"
        month_name = calendar.month_name[parsed.month]
        named_month = rf"(?:{month_name}|{month_name[:3]})\.?"
        yield f"{year}{_DATE_SEPARATOR}{month}{_DATE_SEPARATOR}{day}"
        yield f"{month}{_DATE_SEPARATOR}{day}{_DATE_SEPARATOR}{short_year}"
        yield f"{day}{_DATE_SEPARATOR}{month}{_DATE_SEPARATOR}{short_year}"
        yield rf"{named_month}{_SPACE}{day}{_ORDINAL},?{_SPACE}{year}"
        yield rf"{day}{_ORDINAL}{_SPACE}(?:of{_SPACE})?{named_month},?{_SPACE}{year}"
        return


def _name_word_patterns(value: str) -> Iterable[str]:
    # ponytail: any two to four plain words count as a name, so "New York" also blanks "New"; a name-typed
    # input if that costs too much debugging detail.
    words = [word.strip(",") for word in value.split()]
    if not 2 <= len(words) <= _MAX_NAME_WORDS or not all(_NAME_WORD_RE.fullmatch(word) for word in words):
        return
    for word in words:
        word = word.rstrip(".")
        if len(word) >= _MIN_NAME_WORD_LENGTH:
            yield _not_beside_underscore(re.escape(word))


def _not_beside_underscore(pattern: str) -> str:
    """For a word or a short value: field names such as "first_name" hold these."""
    return f"(?<!_){pattern}(?!_)"


def _value_patterns(value: str) -> Iterator[set[str]]:
    """The value as it is, then the other ways to write it, which can end before a sign that the value ends with."""
    encodings = {
        value,
        urllib.parse.quote(value, safe=""),
        urllib.parse.quote_plus(value),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
        html.escape(value, quote=True),
    }
    literals = {_literal(encoding) for encoding in page_tree_forms(encodings)} - {""}
    if value.isalpha() or len(_solid(value)) < _MIN_INNER_LENGTH:
        literals = {_not_beside_underscore(literal) for literal in literals}
    yield literals
    yield {*_phone_patterns(value), *_date_patterns(value), *_name_word_patterns(value)}


def _any_of(patterns: Iterable[str]) -> str:
    alternatives = "|".join(sorted(patterns, key=lambda pattern: (-len(pattern), pattern)))
    return f"(?:{alternatives}){_END}"


@functools.lru_cache(maxsize=512)
def _compiled_pattern(values: frozenset[str]) -> re.Pattern[str] | None:
    """Matches at each place where a value begins, without taking any text. Its groups hold the values that begin
    there, so one that begins like another one or overlaps it is found as well."""
    alternatives = [
        patterns
        for value in sorted({_without_outer_spaces(value) for value in values})
        if len(value) >= _MIN_VALUE_LENGTH and value.lower() not in _NEVER_MATCHED
        for patterns in _value_patterns(value)
        if patterns
    ]
    if not alternatives:
        return None
    # Each lookahead also holds where its value isn't, and then leaves its group empty.
    groups = "".join(f"(?=({_any_of(patterns)})|)" for patterns in alternatives)
    return re.compile(f"{_START}(?={_any_of(set().union(*alternatives))}){groups}", re.IGNORECASE)


def _value_spans(pattern: re.Pattern[str], text: str, start: int = 0) -> Iterator[tuple[int, int]]:
    """From each place where a value begins to the end of the longest one there. Two can overlap, but none lies inside
    another one."""
    covered = 0
    for match in every_match(pattern, text, start):
        end = max(match.end(group) for group in range(1, pattern.groups + 1))
        if end > covered:
            covered = end
            yield match.start(), end


def redacted_value_finder(values: Collection[str]) -> Callable[[str], Iterator[tuple[int, int]]] | None:
    """Finds where the values stand in a text."""
    pattern = _compiled_pattern(frozenset(values))
    return functools.partial(_value_spans, pattern) if pattern is not None else None


def redacted_value_pattern_source(values: Collection[str]) -> str | None:
    """The matcher as regex source a browser also runs, as ``RegExp(source, "gi")``: keep it valid there.
    A match is empty, and its longest group is the text to hide.
    There ``\\w`` and ``\\d`` are ASCII-only, so next to a non-ASCII letter the browser can match more than Python.
    """
    pattern = _compiled_pattern(frozenset(values))
    return pattern.pattern if pattern is not None else None


def redacted_values_sent(text: str, values: Collection[str]) -> set[tuple[str, str]]:
    """Each value the matcher finds in ``text``, paired with every stretch of ``text`` that matched it."""
    pattern = _compiled_pattern(frozenset(values))
    if pattern is None or not pattern.search(text):
        return set()
    return {
        (value, written)
        for value in values
        if (single := _compiled_pattern(frozenset({value})))
        for match in every_match(single, text)
        for written in filter(None, match.groups())
    }


def redacted_value_text_scrubber(
    values: Collection[str], *, saved_values: Collection[str] = ()
) -> Callable[[str], str] | None:
    """One of ``saved_values`` that a value cuts goes with it, so their own scrub can come later."""
    pattern = _compiled_pattern(frozenset(values))
    if pattern is None:
        return None

    def scrub(text: str) -> str:
        match = pattern.search(text)
        if match is None:
            return text
        return replace_spans(text, _value_spans(pattern, text, match.start()), saved_values)

    return scrub


def unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Names that are equal because a scrub replaced a part of them are numbered, so that every entry stays."""
    result = dict(pairs)
    if len(result) == len(pairs):
        return result
    result = {}
    for key, value in pairs:
        if key in result and REDACTED_SECRET_PLACEHOLDER not in key:
            raise ValueError("duplicate JSON key")
        result[unused_json_key(key, result)] = value
    return result


def _count_json_strings(text: str) -> int:
    return sum(text[match.start()] == '"' for match in _JSON_STRING_OR_PLACEHOLDER_RE.finditer(text))


def _quote_placeholders(text: str) -> str:
    """JSON text in which a scrub replaced a number or an object parses again once the placeholder is a string."""
    if REDACTED_SECRET_PLACEHOLDER not in text:
        return text
    return _JSON_STRING_OR_PLACEHOLDER_RE.sub(
        lambda match: match[0] if match[0].startswith('"') else json.dumps(match[0]), text
    )


def _scrub_json(value: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        scrubbed = scrub(value)
        if scrubbed == REDACTED_SECRET_PLACEHOLDER:
            return scrubbed
        # JSON text can write a letter or a space of a value as an escape, and the search of the text misses it then.
        if (scrubbed != value or "\\" in value) and value.lstrip()[:1] in ("{", "["):
            # A value that is JSON text itself reaches over several strings, so only the search of the text finds it.
            over_strings = scrubbed != value and _count_json_strings(scrubbed) < _count_json_strings(value)
            quoted = _quote_placeholders(scrubbed)
            try:
                nested = json.loads(
                    quoted if over_strings else _quote_placeholders(value), object_pairs_hook=unique_json_keys
                )
                clean = _scrub_json(nested, scrub)
            except (ValueError, RecursionError):
                return scrubbed
            if clean != nested:
                walked = json.dumps(clean, ensure_ascii=False)
                if over_strings or scrubbed == value or scrub(walked) == walked:
                    return walked
            return quoted
        return scrubbed
    if isinstance(value, dict):
        scrubbed_items: dict[str, Any] = {}
        for key, item in value.items():
            scrubbed_items[unused_json_key(scrub(key), scrubbed_items)] = _scrub_json(item, scrub)
        return scrubbed_items
    if isinstance(value, list):
        return [_scrub_json(item, scrub) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Only a number that is the whole value is replaced; a bare placeholder inside a number is not JSON.
        return REDACTED_SECRET_PLACEHOLDER if scrub(json.dumps(value)) == REDACTED_SECRET_PLACEHOLDER else value
    return value


def _scrub_html_tag(tag: re.Match[str], scrub: Callable[[str], str]) -> str:
    attributes = tag.group(2)
    if scrub(attributes) == attributes:
        return tag.group(0)
    parts, position = [tag.group(1)], 0
    for attribute in _HTML_ATTRIBUTE_RE.finditer(attributes):
        name, equals, value = attribute.groups()
        key = name.lower()
        if value is None and key not in _HTML_BOOLEAN_ATTRIBUTES:
            continue
        keywords = _HTML_KEYWORD_VALUES.get(key, _ARIA_STATE_VALUES if key.startswith("aria-") else frozenset())
        if not value or value[1:-1].strip().lower() not in keywords:
            value = scrub(value or "")
        parts += [scrub(attributes[position : attribute.start()]), name, equals or "", value]
        position = attribute.end()
    parts.append(scrub(attributes[position:]))
    return "".join(parts)


def _scrub_html(text: str, scrub: Callable[[str], str]) -> str:
    parts, position = [], 0
    for tag in _HTML_TAG_RE.finditer(text):
        name = tag.group(1).lstrip("</")
        # An unknown name is a tag only if it has the hyphen every custom element's name has.
        if name.lower() not in _HTML_TAG_NAMES and ("-" not in name or scrub(name) != name):
            continue
        parts += [scrub(text[position : tag.start()]), _scrub_html_tag(tag, scrub)]
        position = tag.end()
    parts.append(scrub(text[position:]))
    return "".join(parts)


def scrub_text_bytes(data: bytes, scrub: Callable[[str], str], *, html_document: bool) -> bytes:
    """An HTML document keeps its element and attribute names, so it still parses."""
    text = data.decode("utf-8", errors="replace")
    scrubbed = scrub(text)
    if scrubbed == text:
        return data
    if html_document:
        scrubbed = _scrub_html(text, scrub)
    return scrubbed.encode("utf-8", "backslashreplace")


def scrub_redacted_values_from_bytes(
    data: bytes,
    values: Collection[str],
    *,
    json_document: bool = False,
    html_document: bool = False,
    saved_values: Collection[str] = (),
) -> bytes:
    """Replace the values in stored text. A JSON document is scrubbed string by string and an HTML one keeps
    its element and attribute names, so both still parse."""
    scrub = redacted_value_text_scrubber(values, saved_values=saved_values)
    if scrub is None:
        return data
    if json_document and not html_document:
        try:
            parsed = json.loads(data.decode("utf-8", errors="replace"), object_pairs_hook=unique_json_keys)
            walked = _scrub_json(parsed, scrub)
        except (ValueError, RecursionError):
            pass
        else:
            if walked == parsed:
                return data
            return json.dumps(walked, ensure_ascii=False).encode("utf-8", "backslashreplace")
    return scrub_text_bytes(data, scrub, html_document=html_document)


def _solid(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).lower()


def _holds_json(text: str) -> bool:
    if _HAR_JSON_RE.search(text):
        return True
    starts = _HAR_BASE64_START_RE.findall(text)
    # Whole groups of four characters, which decode without the rest.
    decoded = (base64.b64decode(start[: len(start) // 4 * 4], altchars=b"-_") for start in starts)
    return any(_HAR_DECODED_JSON_START_RE.match(start) for start in decoded)


def _value_finder(values_by_run: Iterable[Collection[str]]) -> Callable[[str], Counter[str]]:
    """The returned function tells how often each value stands in a text. A text that holds JSON is one as a whole."""
    patterns: list[re.Pattern[str]] = []
    inner_values: set[str] = set()
    for values in values_by_run:
        marked = {_without_outer_spaces(value) for value in values}
        marked |= {percent_decoded(value) for value in marked}
        # The host of an address always stays, so the path of a marked link is a value of its own.
        paths = {link[1].rstrip("/") for value in marked if (link := _HAR_LINK_RE.fullmatch(value))}
        marked |= paths | {percent_decoded(path) for path in paths}
        inner_values |= {solid for value in marked if len(solid := _solid(value)) >= _MIN_INNER_LENGTH}
        marked |= {_HAR_GAP_RE.sub("-", value).strip("-") for value in marked}
        # Compiled patterns stay in memory, so a new run in a browser session must not change those of the others.
        if pattern := _compiled_pattern(frozenset(marked)):
            patterns.append(pattern)
    inner_values -= _NEVER_MATCHED

    @functools.lru_cache(maxsize=_MAX_TEXTS_REMEMBERED)
    def finds(text: str) -> Counter[str]:
        decoded = percent_decoded(text)
        # With "-" in every gap, a value is also found when it is split over a path, escaped twice, or written with "_".
        words = _HAR_GAP_RE.sub("-", decoded)
        # Equal forms are read once and still count twice, so that a path can be compared with its parts.
        forms = Counter((text, decoded, words)).items()
        found: Counter[str] = Counter()
        for form, times in forms:
            for pattern in patterns:
                for start, end in _value_spans(pattern, form):
                    found[form[start:end]] += times
        for solid, times in Counter((_solid(decoded), _solid(words))).items():
            # Beside letters too, as in "U123456789".
            found.update({value: solid.count(value) * times for value in inner_values if value in solid})
        if _holds_json(decoded):
            found[decoded] += 1
        return found

    return finds


def _clean_name(name: str, finds: Callable[[str], Counter[str]]) -> str:
    # A shorter value, such as a state's code, stands in many names.
    is_value = any(len(_solid(hit)) >= _MIN_INNER_LENGTH for hit in finds(name))
    return REDACTED_SECRET_PLACEHOLDER if is_value else name


def _is_field_name(name: str) -> bool:
    return _HAR_FIELD_NAME_RE.fullmatch(percent_decoded(name)) is not None


def _path_pieces(
    path: str, finds: Callable[[str], Counter[str]], typed: re.Pattern[str] = _HAR_TYPED_PART_RE
) -> Iterator[_AddressPiece]:
    parts = path.split("/")
    in_parts: Counter[str] = Counter()
    holds_value = []
    for part in parts:
        found = finds(part)
        in_parts.update(found)
        holds_value.append(bool(found))
    # A value can stand across several parts.
    across = bool(finds(path) - in_parts)
    for index, part in enumerate(parts):
        yield "/" if index else "", None
        goes = across or holds_value[index] or typed.search(percent_decoded(part))
        yield part, (path if across else part,) if goes else None


def _field_pieces(
    fields: str, finds: Callable[[str], Counter[str]], field_value: re.Pattern[str] = _HAR_FIELD_VALUE_RE
) -> Iterator[_AddressPiece]:
    """For a query or a fragment, with the character that starts it."""
    has_value = field_value.search(fields)
    occurrences: Counter[str] = Counter()
    for index, field in enumerate(fields[1:].split("&")):
        name, equals, value = field.partition("=")
        if not (has_value and equals and _is_field_name(name) and _clean_name(name, finds) == name):
            name, equals, value = "", "", field
        occurrences[name] += 1
        yield ("&" if index else fields[:1]) + name + equals, None
        # Each box has its own number, because a shared one would tell which boxes hold the same digit.
        yield value, (name, occurrences[name], value)


def redacted_value_address_finder(
    values_by_run: Collection[frozenset[str]],
) -> Callable[[str], Iterator[tuple[int, int]]]:
    """The returned function tells where the addresses in a text hold what `scrub_redacted_values_from_har` takes out of
    one."""
    finds = _value_finder(values_by_run)

    def spans(text: str) -> Iterator[tuple[int, int]]:
        for found in _ADDRESS_IN_TEXT_RE.finditer(text):
            if address := _HAR_ADDRESS_RE.match(text, *found.span()):
                path, query, fragment = address.group(5), address.group(6) or "", address.group(7) or ""
                position = address.start(5)
                for piece, key in itertools.chain(
                    _path_pieces(path, finds, _TYPED_PART_IN_TEXT_RE),
                    _field_pieces(query, finds, _FIELD_VALUE_IN_TEXT_RE),
                    _field_pieces(fragment, finds, _FIELD_VALUE_IN_TEXT_RE),
                ):
                    if piece and key:
                        yield position, position + len(piece)
                    position += len(piece)
        for login in _ADDRESS_LOGIN_RE.finditer(text):
            yield login.span(1)

    return spans


def scrub_redacted_values_from_har(data: bytes, values: Collection[str]) -> bytes:
    """A page can split one value over several boxes, and nothing tells a part from other text. So every form, query and
    cookie value is taken out, and the matcher covers the rest. Raises for a recording that is not JSON."""
    finds = _value_finder([values])
    numbers: dict[tuple[str | int, ...], int] = {}

    def clean(text: str) -> str:
        return REDACTED_SECRET_PLACEHOLDER if finds(text) else text

    def numbered(pieces: Iterable[_AddressPiece]) -> str:
        # Two addresses stay two, and a redirect's target still equals its request.
        return "".join(
            f"{_HAR_ADDRESS_PLACEHOLDER}_{numbers.setdefault(key, len(numbers) + 1)}" if piece and key else piece
            for piece, key in pieces
        )

    def clean_address(address: re.Match[str]) -> str:
        scheme, slashes, host, root, path, query, fragment = address.groups("")
        if slashes and not scheme and "." not in host:
            # Such a "//" can also start a path, whose first part is no host.
            host, root, path = "", "", host + root + path
        pieces = itertools.chain(_path_pieces(path, finds), _field_pieces(query, finds), _field_pieces(fragment, finds))
        return scheme + slashes + host + root + numbered(pieces)

    def walk(node: Any, key: str = "") -> Any:
        if isinstance(node, list):
            # The two lists of fields are written anew below.
            return [] if key in ("params", "queryString") else [walk(item, key) for item in node]
        if isinstance(node, dict):
            return walk_object(node, key)
        if not isinstance(node, str) or not node or key in _HAR_PLAIN_KEYS:
            return node
        if key == "text":
            return REDACTED_SECRET_PLACEHOLDER
        if key == "mimeType":
            media_type, semicolon, parameters = node.partition(";")
            return media_type + semicolon + clean(parameters)
        if key == "path":
            return numbered(_path_pieces(node, finds))
        if key in _HAR_ADDRESS_KEYS or (key == "value" and _HAR_ADDRESS_START_RE.match(node)):
            return _HAR_ADDRESS_RE.sub(clean_address, node, count=1)
        return _HAR_INNER_QUERY_RE.sub(rf"\1{REDACTED_SECRET_PLACEHOLDER}", clean(node))

    def walk_object(node: dict[str, Any], key: str) -> dict[str, Any]:
        field_name = node.get("name") or ""
        if key == "cookies":
            node = node | {"name": _clean_name(field_name, finds), "value": REDACTED_SECRET_PLACEHOLDER}
        elif key == "headers" and field_name.lower() in _HAR_HIDDEN_HEADERS:
            node = node | {"value": REDACTED_SECRET_PLACEHOLDER}
        is_plain = key == "headers" and _HAR_PLAIN_HEADER_RE.fullmatch(field_name)
        cleaned = {
            name: item if is_plain and name == "value" else walk(item, name)
            for name, item in node.items()
            if name not in _HAR_DROPPED_KEYS
        }
        if "queryString" in node:
            query = cleaned["url"].partition("#")[0].partition("?")[2]
            fields = urllib.parse.parse_qsl(query, keep_blank_values=True)
            cleaned["queryString"] = [{"name": name, "value": value} for name, value in fields]
        # A HAR may leave out the value of an uploaded file.
        params = [
            {"name": field.get("name") or "", "value": field.get("value") or ""} for field in node.get("params") or []
        ]
        if any(field["value"].strip("=") for field in params) and all(
            _is_field_name(field["name"]) for field in params
        ):
            cleaned["params"] = [
                {"name": _clean_name(field["name"], finds), "value": field["value"] and REDACTED_SECRET_PLACEHOLDER}
                for field in params
            ]
        elif params:
            # Other data that was sent under a form's content type, such as JSON, holds values in its names.
            cleaned["text"] = REDACTED_SECRET_PLACEHOLDER
        return cleaned

    return json.dumps(walk(json.loads(data))).encode()
