"""Where a quote stands in what the customer wrote."""

from __future__ import annotations

import unicodedata

# Stands where another text was put in, such as a page's value. No quote goes across it.
LEFT_OUT = "[…]"

_LINES_AROUND = 5
# Quotation marks and bold type, which a model changes or drops when it copies a text.
_NOT_COPIED = str.maketrans(dict.fromkeys("\"'“”„‟«»‹›‘’‚‛ʼ`´*「」『』", " "))


def _words_and_marks(text: str) -> list[str]:
    """Its words, numbers, and marks in their order. Spaces, capitals, kinds of dashes, and signs that nobody sees
    don't count."""
    even = unicodedata.normalize("NFKC", text.translate(_NOT_COPIED)).casefold()
    return "".join(
        char if (kind := unicodedata.category(char))[0] in "LMN" else {"Cf": "", "Pd": " - "}.get(kind, f" {char} ")
        for char in even
    ).split()


def quoted_words(quote: str) -> list[str]:
    """What two quotes share if they are the same one. Marks at the two ends don't count."""
    parts = _words_and_marks(quote)
    words = [place for place, part in enumerate(parts) if part[0].isalnum()]
    return parts[words[0] : words[-1] + 1] if words else []


def lines_around(quote: str, text: str) -> str | None:
    """The lines where the quote stands in the text word for word and in one piece, with some lines before and after
    them; None if it stands nowhere."""
    if not (quoted := quoted_words(quote)):
        return None
    lines = [line for line in text.splitlines() if line.strip()]
    written: list[tuple[str, int]] = []
    for number, line in enumerate(lines):
        for place, piece in enumerate(line.split(LEFT_OUT)):
            if place:
                # No part of a quote is equal to it: in a quote, its dots are three marks.
                written.append((LEFT_OUT, number))
            written += [(part, number) for part in _words_and_marks(piece)]
    parts = [part for part, _ in written]
    for start in range(len(parts) - len(quoted) + 1):
        end = start + len(quoted)
        if parts[start:end] == quoted:
            first, last = written[start][1], written[end - 1][1]
            return "\n".join(lines[max(0, first - _LINES_AROUND) : last + _LINES_AROUND + 1])
    return None
