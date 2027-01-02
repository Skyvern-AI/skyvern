"""The single values inside a text that holds several, such as "Jane Doe, President, 000-12-3456".

For stored files, logs, the screen and our own run page only: in a run's result, a part such as "President" is
mostly the site's word.
"""

import calendar
import functools
import html
import itertools
import re
from collections.abc import Iterable, Iterator
from typing import NamedTuple

from skyvern.utils.redacted_input_values import WHOLE_TEXT_MARK, name_words

MAX_VALUE_PARTS_PER_RUN = 500
# In UTF-8: "Anna" counts and "Ann" doesn't, but two Chinese signs can be a whole name.
_MIN_BYTES = 4
_MIN_DIGITS = 5
_MAX_SHORT_TEXT_WORDS = 4
# For a number written in pieces: as few digits as a phone number has, and as many as a card number.
_MIN_JOINED_DIGITS, _MAX_JOINED_DIGITS = 7, 16
_MAX_PIECES, _MAX_EQUALLY_JOINED_PIECES = 8, 4
# The small words inside a name, as in "Mary Beth de la Cruz".
_NAME_PARTICLES = frozenset("al bin da das de del den der di do dos du el ibn la le ter van von y zu".split())
# In a name or a title these say nothing by themselves, and they stand all over a page.
_JOINING_WORDS = _NAME_PARTICLES | frozenset("and at co corp for in inc jr llc llp ltd of on or sr the to".split())
# The words of labels, and of the buttons that a run needs. A label that is missing here is hidden too, and a value that
# is one of these stays readable.
_LABEL_WORDS = frozenset(
    "account address age agent amount applicant back birth birthday born business cancel cell city client code "
    "comments company contact continue country county customer date department details dob dr driver drivers due "
    "effective ein email emergency employee employer expiration expires expiry fax first full gender group hire hired "
    "home id issued itin job kin last legal license login mailing maiden marital member middle mr mrs ms name next no "
    "none notes number occupation officer organization other owner ownership passport password patient percentage "
    "permit person phone pin policy position preferred primary provider relationship role save search secondary "
    "security sex sign signature social spouse ss ssn start state status submit tax tel telephone tin title type "
    "unknown url user username visit website work yes zip".split()
)
_COMMON_WORDS = _JOINING_WORDS | _LABEL_WORDS
# Beside a house number, one of these tells an address from a name.
_STREET_WORDS = frozenset(
    "apt ave avenue blvd boulevard box building circle court ct dr drive floor highway hwy lane ln parkway pkwy pl "
    "place plaza rd road room sq square st ste street suite terrace trail unit way".split()
)
_HOUSE_NUMBER_RE = re.compile(r"\d{1,6}[A-Za-z]?")
_ADDRESS = rf"{_HOUSE_NUMBER_RE.pattern}(?:\s+(?!\d+\s)[^\s,]+){{1,4}}?\s+(?i:{'|'.join(sorted(_STREET_WORDS))})\b"
_ADDRESS_RE = re.compile(rf"(?<!\S){_ADDRESS}")
# Also "Next of Kin", and the "1 Name" of a numbered list, but not the "1 State" of "1 State Street".
_FIRST_LABELS_RE = re.compile(
    rf"\A\W*(?:(?!{_ADDRESS})\d{{1,3}}\s+)?(?:(?i:{'|'.join(sorted(_LABEL_WORDS))})\.?\s+(?:of\s+)?)+"
)
# Also the invisible signs that come along when a text is copied.
_AROUND = (
    " \t\r\n\xa0\0,.:;=!?'`\"‘’“”„«»()[]{}<>#*~$•·&@+/\\|-–—"
    "\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\ufe0f\ufeff"
)

_LINK = (
    r"""(?<![\w+.\-])(?:(?:[A-Za-z][\w+.\-]*://|www\.)[^\s,<>"'“”]+"""
    r"""|(?:[a-z\d\-]+\.)+[a-z]{2,}(?![\w@])(?:/[^\s,<>"'“”]*)?)"""
)
_IN_EMAIL = r"""[^\s,:<>()\[\]{}"“”=/&@\u2012-\u2015]"""
_EMAIL = rf"(?<!{_IN_EMAIL}){_IN_EMAIL}++@(?:[\w\-]+\.)+[^\W\d_]{{2,}}"
_MONTH = rf"(?:{'|'.join([*calendar.month_name[1:], *calendar.month_abbr[1:], 'Sept'])})\.?"
_DAY = r"\d{1,2}(?:st|nd|rd|th|\.)?"
_WRITTEN_DATE = (
    rf"(?i:\b(?:{_MONTH}[\s\-/]+{_DAY}|{_DAY}[\s\-/]+(?:of\s+)?{_MONTH})(?:[\s,\-/]+\d{{4}}|[\-/]\d{{2}})\b)"
)
# "123,000-12-3456" is a number behind a comma, and "120,000-150,000" two amounts.
_AMOUNT = r"(?<![^\W_])\d{1,3}(?:,\d{3}){1,5}(?:\.\d+)?(?!\w|[/,]\d|-\d(?!\d{0,2},\d{3}))"
# No sign may cut these.
_UNCUT_RE = re.compile("|".join((_EMAIL, _LINK, _WRITTEN_DATE, _AMOUNT)))

# Also the bullets, arrows and other symbols that begin the lines of a list copied from elsewhere.
_BREAK_RE = re.compile(
    "[;|·\t\n\v\f\r\x85；，、。\u2016\u2020-\u2029\u203b\u2043\u2190-\u2211\u2213-\u2bff\ue000-\uf8ff\U0001f000-\U0001faff]"
)
# "1.", "(1)", "#1" or "a.", and the "1" in front of a single word.
_LIST_MARK_RE = re.compile(
    r"(?<![^\s,])(?:#\d{1,3}(?!\S)|\(?#?\d{1,3}[.)](?!\d)|\(?[a-z]{1,3}[.)])"
    r"|^\s*\d{1,3}(?=\s+[^\W\d_]+(?:['’\-][^\W\d_]+)*\s*(?:[^\w\s]|\Z))"
)
# The "1." of "1.jane@example.test", "1.000-12-3456" and "1.2/17/1991" could also belong to what follows.
_TIGHT_LIST_MARK_RE = re.compile(r"(?<![^\s,])[(#]*\d{1,2}[.)\-:](?=\S+@|\d{3}|\d{1,2}([/\-])\d{1,2}\1\d)")
# Signs without a space that can separate too, as in "Doe/Jane" and "Jane Doe-President-000-12-3456", but not the
# hyphen of "Follow-up".
_TIGHT_SIGN_RE = re.compile(
    r"(?<=[^\W\d_]{2})(?:[/&+](?=[^\W\d_](?:\w|['’]))|-(?=[^\W\d_a-z]\w)|[/\-](?=\$?\d))"
    r"|(?<=\d)[/\-](?=[^\W\d_](?:[^\W\d_]|['’]))"
)
# Not the one in "10:30".
_COLON_RE = re.compile(r"[：=]|:(?:(?<!\d:)|(?!\d))")
# Long dashes, brackets, quotes, "#" and two spaces always separate. A sign such as "-" or "&" does so doubled or with
# a space beside it.
_BETWEEN_RE = re.compile(
    r"""[\0\\\u2012-\u2015\u2212()\[\]{}<>"“”„«»‹›（）【】・#]|\s{2,}|[\-\u2010\u2011/&+~*@]{2,}"""
    r"""|(?<!\S)[\-\u2010\u2011/&+~*@]|[\-\u2010\u2011/&+~*@](?!\S)|(?<!\S)(?i:and|or|aka|dba|c/o)(?!\S)"""
)
_SIGN_RE = re.compile(f",|{_BETWEEN_RE.pattern}")
_POSSESSIVE_RE = re.compile(r"['’]s\Z")

_TOKEN = r"[A-Za-z\d]*\d[A-Za-z\d]*"
_TOKEN_RE = re.compile(rf"(?<![A-Za-z\d]){_TOKEN}")
# One sign joins all pieces of a number, and slashes only those of a date: "A1234567/000-12-3456" is two.
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z\d])(?:(?:\d{1,2}/\d{1,2}/(?:\d{4}|\d\d)|\d{4}/\d{1,2}/\d{1,2})(?![A-Za-z\d])"
    rf"|{_TOKEN}(?:([._\-]){_TOKEN}(?:\1{_TOKEN})*)?)"
)
# The number of "000-12-3456 Doe, Jane", but not that of "1500 Broadway, New York".
_LONG_NUMBER_RE = re.compile(rf"(?<!\S)[^\s\d]*(?:\d[^\s\d]*){{{_MIN_JOINED_DIGITS},}}")
_GAP_RE = re.compile(r"[\s()./_\-\u2010-\u2015\u2212]{1,4}")
# The "T" of "1991-02-17T10:00" and the "x" of "555-0143x12".
_LETTER_IN_NUMBER_RE = re.compile(r"(?<=\d)T(?=\d\d:)|(?<=\d{4})[xX](?=\d{1,5}(?!\w))")
_DASH_RE = re.compile(r"\s*([./\-\u2010-\u2015\u2212])\s*")
_SHORT_DATE_RE = re.compile(r"\d{1,2}([./\-])\d{1,2}\1\d{2}")
# Each one of "2 / 7 / 1991-3 / 8 / 1992".
_SPACED_DATE_RE = re.compile(r"(?<!\d)\d{1,2}\s?([./\-])\s?\d{1,2}\s?\1\s?\d{4}(?!\d)")


def _count_digits(text: str) -> int:
    return sum(map(str.isdigit, text))


def _bare(text: str) -> str:
    """Without signs, as the lists above write a word: "D.O.B." is "dob"."""
    return re.sub(r"[\W_]+", "", text).lower()


def _counts_alone(number: str) -> bool:
    return _count_digits(number) >= _MIN_DIGITS or bool(_SHORT_DATE_RE.fullmatch(_plain_number(number)))


def _numbers(line: str) -> Iterator[tuple[int, str]]:
    """Each number with its rank, also one written in pieces, as in "(916) 555 0143" or "02 / 17 / 1991"."""
    line = _LETTER_IN_NUMBER_RE.sub(" ", line)
    yield from ((0, number[0]) for regex in (_TOKEN_RE, _SPACED_DATE_RE) for number in regex.finditer(line))
    chains: list[list[re.Match[str]]] = []
    for number in _NUMBER_RE.finditer(line):
        pieces = [*_TOKEN_RE.finditer(line, *number.span())]
        # More than that are several numbers, as in "1990-01-02-1995-03-04".
        if len(pieces) <= _MAX_EQUALLY_JOINED_PIECES and _count_digits(number[0]) <= _MAX_JOINED_DIGITS:
            pieces = [number]
        for piece in pieces:
            if chains and _GAP_RE.fullmatch(line, chains[-1][-1].end(), piece.start()):
                chains[-1].append(piece)
            else:
                chains.append([piece])
    for chain in chains:
        digits = [_count_digits(piece[0]) for piece in chain]
        alone = [_counts_alone(piece[0]) for piece in chain]
        yield from ((0, piece[0]) for piece in chain)
        if len(chain) <= _MAX_PIECES:
            is_one = sum(digits) <= _MAX_JOINED_DIGITS and sum(count >= _MIN_JOINED_DIGITS for count in digits) < 2
            yield 0 if is_one and not all(alone) else 3, line[chain[0].start() : chain[-1].end()]
        # Between two numbers often stands another sign than inside them, as in "2 / 7 / 1991 - 3 / 8 / 1992".
        last = 0
        for gap, same in itertools.groupby(line[one.end() : other.start()] for one, other in itertools.pairwise(chain)):
            first, last = last, last + len([*same])
            is_short = last - first < _MAX_PIECES and sum(digits[first : last + 1]) <= _MAX_JOINED_DIGITS
            if is_short and "(" not in gap and ")" not in gap:
                yield 3 if all(alone[first : last + 1]) else 0, line[chain[first].start() : chain[last].end()]
        # Two numbers can also stand side by side, as in "916 555 0143 916 555 0144".
        for first in range(len(chain)):
            for last in range(first + 1, min(first + _MAX_PIECES, len(chain))):
                if _MIN_JOINED_DIGITS <= sum(digits[first : last + 1]) <= _MAX_JOINED_DIGITS:
                    # With more digits than a short phone number, a piece is a number by itself, such as a date.
                    may_be_one = max(digits[first : last + 1]) <= _MIN_JOINED_DIGITS
                    yield 2 if may_be_one else 3, line[chain[first].start() : chain[last].end()]


def _plain_number(number: str) -> str:
    """Without spaces beside its signs, and with the "-" that a site writes for a long dash."""
    return _DASH_RE.sub(lambda sign: sign[1] if sign[1] in "./" else "-", number)


def _is_known_label(word: str) -> bool:
    """Whether a word before a colon belongs to the label, such as "Phone", "of", "2" or "-"."""
    word = word.strip(_AROUND)
    bare = _bare(word)
    # Not the last name in "Mary Van".
    is_listed = bare in _COMMON_WORDS and bare not in _NAME_PARTICLES
    return not word or is_listed or (word.isdigit() and len(word) < 3)


def _is_label(word: str) -> bool:
    return _is_known_label(word) or word.strip(_AROUND)[0].islower()


def _without_label(text: str) -> str:
    """What stands before a colon, less the label at its end: of "Jane Doe - Phone" the name. Small words, or one word
    alone, are a label too if they are in no list, but not "MD4850" and not the first name in "Doe, Jane"."""
    text = text.rstrip(_AROUND)
    last = _SIGN_RE.split(text)[-1]
    words = last.split()
    between = _BETWEEN_RE.split(text)[-1]
    name = name_words(_FIRST_LABELS_RE.sub("", between)) if "," in between else []
    is_value = _count_digits(last) >= 4 or sum(_bare(word) not in _NAME_PARTICLES for word in name) == 2
    label = [*itertools.takewhile(_is_known_label, reversed(words))]
    if not label and not is_value:
        label = [*itertools.takewhile(_is_label, reversed(words))] if len(words) > 1 else words
    kept = last.rsplit(maxsplit=len(label))[0] if len(label) < len(words) else ""
    return _POSSESSIVE_RE.sub("", text[: len(text) - len(last)] + kept)


def _in_name(word: str, joining_words: frozenset[str] = _NAME_PARTICLES) -> bool:
    return _bare(word) in joining_words or (not _is_label(word) and name_words(word) == [word])


def _names(words: Iterable[str], joining_words: frozenset[str] = _NAME_PARTICLES) -> Iterator[str]:
    """Each name of two or more words, also with joining words inside it."""
    for in_name, neighbors in itertools.groupby(words, key=lambda word: _in_name(word, joining_words)):
        name = [_POSSESSIVE_RE.sub("", word) for word in neighbors]
        telling = [index for index, word in enumerate(name) if _bare(word) not in _JOINING_WORDS]
        if in_name and len(telling) > 1:
            yield " ".join(name[telling[0] : telling[-1] + 1])


def _inside(text: str, beside_number: bool) -> Iterator[str]:
    """The addresses, names and codes inside a longer text, as in "1 Jane Doe RN-1234 12 Oak Ridge Road"."""
    yield from _ADDRESS_RE.findall(text)
    words = [] if name_words(text) else _ADDRESS_RE.sub(" \0 ", text).split()
    has_house_number = any(map(_HOUSE_NUMBER_RE.fullmatch, words))
    # In a sentence without a number, "Submit Order" can also be a button to click. "Port of Fairview" is one name too.
    for joining_words, each_word in ((_NAME_PARTICLES, beside_number), (_JOINING_WORDS, False)):
        for name in _names(words, joining_words):
            if not has_house_number or _STREET_WORDS.isdisjoint(map(_bare, name.split())):
                yield name if each_word else name + WHOLE_TEXT_MARK
    yield from (word for word in words if any(map(str.isdigit, word)) and any(map(str.isupper, word)))


def _last_names_first(text: str) -> Iterator[str]:
    """Each name like "Lee, Anna" or "de Vos, Jan". That comma is no end of a value, and "Lee" alone is too short."""
    for before, behind in itertools.pairwise(text.split(",")):
        last = _FIRST_LABELS_RE.sub("", _LONG_NUMBER_RE.split(before)[-1]).split()
        first = [*itertools.takewhile(_in_name, _FIRST_LABELS_RE.sub("", behind).split())][:2]
        is_last_name = all(map(_in_name, last)) and sum(_bare(word) not in _NAME_PARTICLES for word in last) == 1
        if first and is_last_name:
            # Not for "Springfield, CA".
            if not any(len(word) < 3 and word.isupper() for word in (last[-1], first[0])):
                yield " ".join([*first, *last])


def _texts(line: str) -> Iterator[str]:
    """The line, cut at ever more of its signs: a comma can also stand inside one value, as in "Doe, Jane"."""
    for reading in {line, _TIGHT_SIGN_RE.sub(", ", line)}:
        for item in _LIST_MARK_RE.split(reading):
            *before_colons, rest = _COLON_RE.split(item)
            for text in (*map(_without_label, before_colons), rest):
                for part in {text, *_BETWEEN_RE.split(text)}:
                    yield part
                    yield from _last_names_first(part)
                    beside_number = any(map(str.isdigit, part))
                    for piece in part.split(","):
                        yield from (piece, _FIRST_LABELS_RE.sub("", piece))
                        yield from _inside(piece, beside_number)


def _telling(text: str) -> Iterator[str]:
    """The text, if it says something by itself, and the names in it. Numbers are read from the whole line."""
    words = text.split()
    telling = [word for word in words if _bare(word) not in _COMMON_WORDS]
    has_small_word = any(word[0].islower() and not any(map(str.isdigit, word)) for word in telling)
    if (
        "\0" in text
        or len(_bare(text).encode()) < _MIN_BYTES
        or not any(map(str.isalpha, "".join(telling)))
        # "headache" or "and fatigue", but not "Social anxiety".
        or (has_small_word and sum(_bare(word) not in _JOINING_WORDS for word in words) == 1)
    ):
        return
    name = name_words(text) or name_words(" ".join(word for word in words if _bare(word) not in _NAME_PARTICLES))
    if not name or (len(telling) == len(words) and not has_small_word and "," not in text):
        yield text
        return
    # The matcher hides each word of a name alone too, and "of", "Owner" or "headache" stand all over a page.
    yield text + WHOLE_TEXT_MARK
    if "," not in text:
        for inner_name in [*_names(name)] if has_small_word else [" ".join(telling)]:
            yield from _telling(inner_name)


def _parts(value: str) -> Iterator[tuple[int, str]]:
    """Each part with its rank: 0 for numbers and emails, 1 for names and short texts, 2 for groups of digits that may
    be one number, 3 for longer readings, and 4 for a text with a comma, because what it holds are parts too."""
    lines = _BREAK_RE.split(value)
    for line in {*lines, *(_TIGHT_LIST_MARK_RE.sub("", _LIST_MARK_RE.sub(" ", line)) for line in lines)}:
        for uncut in _UNCUT_RE.findall(line):
            if any(map(str.isalpha, uncut)) or _count_digits(uncut) >= _MIN_DIGITS:
                yield 0, uncut.strip(_AROUND)
        line = _UNCUT_RE.sub(" \0 ", line)
        for rank, number in _numbers(line):
            if _counts_alone(number):
                yield from ((rank, number), (rank, _plain_number(number)))
        for text in _texts(line):
            for part in _telling(text.strip(_AROUND)):
                is_long = part[-1] == WHOLE_TEXT_MARK or len(part.split()) > _MAX_SHORT_TEXT_WORDS
                yield 4 if "," in part else 3 if is_long else 1, part


def _holds_another(part: str, ranks: dict[str, int]) -> bool:
    """Whether another part stands inside this one. A name or an address is one value."""
    words = part.split()
    if len(words) < 2 or name_words(part) or _ADDRESS_RE.fullmatch(part):
        return False
    spans = itertools.combinations(range(len(words) + 1), 2)
    inner = (" ".join(words[first:last]).strip(_AROUND) for first, last in spans if last - first < len(words))
    return any(ranks.get(text, 2) < 2 for text in inner)


def _ranked_parts(values: frozenset[str]) -> dict[str, int]:
    ranks: dict[str, int] = {}
    for value in values:
        # Of one name, the matcher hides each word already.
        for rank, part in () if " ".join(name_words(value)) == value.strip() else _parts(value):
            if part.removesuffix(WHOLE_TEXT_MARK) != value.strip():
                ranks[part] = min(rank, ranks.get(part, rank))
    for part, rank in [*ranks.items()]:
        if rank == 1 and _holds_another(part, ranks):
            ranks[part] = 3
    for text in [*values, *ranks]:
        # Stored HTML writes "O'Brien &amp; Sons", and the matcher knows only the spelling that escapes the quote too.
        escaped = html.escape(text, quote=False)
        if escaped not in (text, html.escape(text)):
            ranks[escaped] = ranks.get(text, 0)
    return ranks


class ValueParts(NamedTuple):
    with_values: frozenset[str]
    found: int
    error_type: str | None = None


@functools.lru_cache(maxsize=512)
def read_value_parts(values: frozenset[str]) -> ValueParts:
    """The values with at most `MAX_VALUE_PARTS_PER_RUN` of their parts, and how many parts were found."""
    try:
        ranks = _ranked_parts(values)
    except Exception as error:
        # The whole values stay hidden then. Not logged here, because the scrub of each log line calls this.
        return ValueParts(values, 0, type(error).__name__)
    kept = sorted(ranks, key=lambda part: (ranks[part], -len(part), part))[:MAX_VALUE_PARTS_PER_RUN]
    return ValueParts(values.union(kept), len(ranks))


def with_value_parts(values: frozenset[str]) -> frozenset[str]:
    """The values, and each value inside a text that holds several."""
    return read_value_parts(values).with_values
