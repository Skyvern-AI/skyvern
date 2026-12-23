"""Loose matching for the values of workflow inputs marked ``redacted``.

The model reads these values; only stored copies, logs and the screen are covered, so this errs toward too much.
"""

import calendar
import functools
import html
import json
import re
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import datetime
from typing import Any

from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER
from skyvern.utils.strings import page_tree_forms

# ponytail: one regex alternation, so cost grows with the number of values; a token index if runs need more.
MAX_REDACTED_VALUES_PER_RUN = 100
_MIN_VALUE_LENGTH = 2
_MIN_PHONE_DIGITS = 7
_MIN_NAME_WORD_LENGTH = 2
_MAX_NAME_WORDS = 4
# A yes/no input written as text is not personal data, and stored text holds these words as verdicts that are read back.
_NEVER_MATCHED = frozenset({"true", "false"})

_DIGITS_AND_PUNCTUATION_RE = re.compile(r"[\d\s().+\-]+")
# A browser writes a non-breaking space in page HTML as "&nbsp;".
_SPACE = r"(?:\s|&nbsp;)"
_DIGIT_SEPARATOR = r"(?:[\s().+\-]|%20|%28|%29|&nbsp;){0,3}"
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%d %B %Y")
_DATE_SEPARATOR = r"(?:[-/.]|%2F)"
_ORDINAL = r"(?:st|nd|rd|th)?"
_NAME_WORD_RE = re.compile(r"[^\W\d_]+(?:['’.\-][^\W\d_]+)*\.?")
# A value can follow a JSON escape or a URL escape, whose last character would read as part of a word, and a
# date can be followed by the "T" of a timestamp.
_START = r"(?:(?<!\w)|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))"
_END = r"(?:(?!\w)|(?=T\d\d(?::|%3A)))"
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


def _literal(text: str) -> str:
    return f"{_SPACE}+".join(re.escape(part) for part in text.split())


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
        yield rf"{named_month}{_SPACE}+{day}{_ORDINAL},?{_SPACE}+{year}"
        yield rf"{day}{_ORDINAL}{_SPACE}+(?:of{_SPACE}+)?{named_month},?{_SPACE}+{year}"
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
            yield re.escape(word)


def _value_patterns(value: str) -> set[str]:
    encodings = {
        value,
        urllib.parse.quote(value, safe=""),
        urllib.parse.quote_plus(value),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
        html.escape(value, quote=True),
    }
    patterns = {_literal(encoding) for encoding in page_tree_forms(encodings)}
    patterns.update(_phone_patterns(value))
    patterns.update(_date_patterns(value))
    patterns.update(_name_word_patterns(value))
    return patterns


@functools.lru_cache(maxsize=256)
def _compiled_pattern(values: frozenset[str]) -> re.Pattern[str] | None:
    patterns: set[str] = set()
    for value in values:
        value = value.strip()
        if len(value) >= _MIN_VALUE_LENGTH and value.lower() not in _NEVER_MATCHED:
            patterns |= _value_patterns(value)
    if not patterns:
        return None
    alternatives = "|".join(sorted(patterns, key=len, reverse=True))
    return re.compile(f"{_START}(?:{alternatives}){_END}", re.IGNORECASE)


def redacted_value_pattern_source(values: Collection[str]) -> str | None:
    """The matcher as regex source a browser also runs, as ``RegExp(source, "gi")``: keep it valid there.
    There ``\\w`` and ``\\d`` are ASCII-only, so next to a non-ASCII letter the browser can match more than Python.
    """
    pattern = _compiled_pattern(frozenset(values))
    return pattern.pattern if pattern is not None else None


def redacted_values_sent(text: str, values: Collection[str]) -> set[tuple[str, str]]:
    """Each value the matcher finds in ``text``, paired with the stretch of ``text`` that matched it."""
    pattern = _compiled_pattern(frozenset(values))
    if pattern is None or not pattern.search(text):
        return set()
    return {
        (value, match.group())
        for value in values
        if (single := _compiled_pattern(frozenset({value})))
        for match in single.finditer(text)
    }


def redacted_value_text_scrubber(values: Collection[str]) -> Callable[[str], str] | None:
    pattern = _compiled_pattern(frozenset(values))
    if pattern is None:
        return None
    return lambda text: pattern.sub(REDACTED_SECRET_PLACEHOLDER, text)


def unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _scrub_json(value: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        scrubbed = scrub(value)
        if scrubbed != value and value.lstrip()[:1] in ("{", "["):
            try:
                nested = json.loads(value, object_pairs_hook=unique_json_keys)
                walked = json.dumps(_scrub_json(nested, scrub), ensure_ascii=False)
            except ValueError:
                return scrubbed
            return walked if scrub(walked) == walked else scrubbed
        return scrubbed
    if isinstance(value, dict):
        scrubbed_items = {scrub(key): _scrub_json(item, scrub) for key, item in value.items()}
        if len(scrubbed_items) != len(value):
            # Two keys became the same placeholder; the caller scrubs the document as plain text instead.
            raise ValueError("scrubbed JSON keys collide")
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
    data: bytes, values: Collection[str], *, json_document: bool = False, html_document: bool = False
) -> bytes:
    """Replace the values in stored text. A JSON document is scrubbed string by string and an HTML one keeps
    its element and attribute names, so both still parse."""
    scrub = redacted_value_text_scrubber(values)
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
