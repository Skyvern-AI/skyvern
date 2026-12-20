"""Tells a code block's author that the source accesses the browser's cookies or stored site data, or sends network
requests. A notice and never a refusal, because a block has full access to its own run's browser; it matches source
text, so it is easy to evade and its silence says nothing about a block."""

from __future__ import annotations

import io
import re
import tokenize

from skyvern.utils.strings import join_phrases

_MAX_LISTED_LINES = 3

_BEHAVIORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "accesses the browser's cookies",
        re.compile(r"\bdocument\s*\.\s*cookie\b|\bcookieStore\b|\.cookies\s*\(|\bstorage_state\b"),
    ),
    (
        "accesses the browser's stored site data",
        re.compile(r"\b(?:localStorage|sessionStorage|indexedDB)\b|\bstorage_state\b"),
    ),
    (
        "sends network requests",
        re.compile(
            r"\bfetch\s*\(|\bXMLHttpRequest\b|\bsendBeacon\b|\b(?:WebSocket|EventSource)\s*\("
            r"|\.request\s*\.\s*(?:get|post|put|patch|delete|head|fetch)\s*\("
        ),
    ),
)
_FULL_ACCESS_NOTE = (
    "A code block has full access to its run's browser, including signed-in sessions, "
    "so check that you trust this code before you save or run it."
)


def _sensitive_code_summary(code: str) -> str | None:
    """What one block's source does, with line numbers, or None when it matches nothing."""
    lines = _lines_without_comments(code)
    phrases: list[str] = []
    for phrase, pattern in _BEHAVIORS:
        matched = [number for number, line in enumerate(lines, start=1) if pattern.search(line)]
        if matched:
            phrases.append(f"{phrase} ({_line_reference(matched)})")
    return f"This code {join_phrases(phrases, 'and')}." if phrases else None


def sensitive_code_message(code: str) -> str | None:
    """The warning shown to the block's author: the summary, then what a code block can reach."""
    summary = _sensitive_code_summary(code)
    return f"{summary} {_FULL_ACCESS_NOTE}" if summary else None


def _line_reference(lines: list[int]) -> str:
    listed = ", ".join(str(line) for line in lines[:_MAX_LISTED_LINES])
    more = " and more" if len(lines) > _MAX_LISTED_LINES else ""
    return f"{'line' if len(lines) == 1 else 'lines'} {listed}{more}"


def _lines_without_comments(code: str) -> list[str]:
    # A comment runs nothing. Source Python cannot tokenize (a Jinja template, say) is searched as written.
    lines = code.split("\n")
    try:
        comments = [
            token for token in tokenize.generate_tokens(io.StringIO(code).readline) if token.type == tokenize.COMMENT
        ]
    except (IndentationError, SyntaxError, tokenize.TokenError, ValueError):
        return lines
    for token in comments:
        row, start, end = token.start[0] - 1, token.start[1], token.end[1]
        # Cut only where the tokenizer's position holds the comment, so a row it numbers differently keeps its code.
        if row < len(lines) and lines[row][start:end] == token.string:
            lines[row] = lines[row][:start] + lines[row][end:]
    return lines
