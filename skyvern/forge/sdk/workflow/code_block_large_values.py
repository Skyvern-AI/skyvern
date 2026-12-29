"""Gives a code block the large values of its template as inputs instead of as source text, which travels in one message
of limited size and can take 170 times its size in memory when it is parsed. A value moves only where the block then
works on exactly the same data."""

from __future__ import annotations

import ast
import json
import re
import textwrap
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

# Shorter code stays as it was rendered, byte for byte.
LARGE_CODE_CHARS = 1024 * 1024
_LARGE_VALUE_CHARS = 64 * 1024

_NAME_PREFIX = "filled_in_value_"
_NAME_RE = re.compile(rf"{_NAME_PREFIX}\d+")

# JSON that Python source reads the same way: without true, false, and null, and in a string without `\/`, a character
# written as two escapes, and the line separators after which both executors insert an indent.
_JSON_AS_IN_PYTHON_RE = re.compile(
    r"""(?: [^"a-zA-Z]++ | [eE] | " [^"\\\x85\u2028\u2029]*+
        (?: \\ (?! / | u[dD][89a-fA-F] ) . [^"\\\x85\u2028\u2029]*+ )*+ " )*+""",
    re.VERBOSE,
)

_NAMESPACE_READERS = frozenset({"dir", "globals", "locals", "vars"})


def take_out_large_values(code: str, render: Callable[[Callable[[object], object]], str]) -> tuple[str, dict[str, str]]:
    """The code with a name in place of each large value, and each name's value as JSON; `code` itself if none can move.
    `render` renders the template of `code` once more, passing each value through a function before it becomes text."""
    if len(code) <= LARGE_CODE_CHARS:
        return code, {}
    sources: dict[str, object] = {}
    texts: dict[str, str] = {}

    def name_if_large(value: object) -> object:
        text = str(value)
        if len(text) < _LARGE_VALUE_CHARS:
            return value
        name = f"{_NAME_PREFIX}{len(texts) + 1}"
        sources[name], texts[name] = value, text
        return name

    try:
        named_code = render(name_if_large)
    except Exception:
        return code, {}

    def with_texts(*, but_names_for: Collection[str]) -> str:
        return _NAME_RE.sub(
            lambda match: match[0] if match[0] in but_names_for else texts.get(match[0], match[0]), named_code
        )

    if not texts or with_texts(but_names_for=()) != code:
        return code, {}
    standing_alone = _names_standing_alone(named_code)
    values: dict[str, str] = {}
    for name, text in texts.items():
        if name not in standing_alone:
            continue
        try:
            value = _as_json(sources[name], text)
        except (ValueError, TypeError, RecursionError):
            continue
        # Source text makes a new list or table each time it runs; an input is one object. A number stays: `-1 ** 2`.
        if value[0] == '"' or (value[0] in "[{" and not standing_alone[name]):
            values[name] = value
    if not values:
        return code, {}
    short_code = with_texts(but_names_for=values)
    # A text that stays can say such a name too, and Python reads an identifier in its NFKC form.
    names_said = unicodedata.normalize("NFKC", short_code).count(_NAME_PREFIX)
    if names_said != sum(name in values for name in _NAME_RE.findall(named_code)):
        return code, {}
    # It can also change what stands around a name.
    if short_code != named_code and _names_standing_alone(short_code) != {n: standing_alone[n] for n in values}:
        return code, {}
    return short_code, values


def inputs_with(values: Mapping[str, str], parameters: Mapping[str, Any]) -> dict[str, Any]:
    """The inputs of one run: `values` from `take_out_large_values`, read anew for each run, and its parameters."""
    inputs = {name: json.loads(text) for name, text in values.items()}
    # The parameters come second: of two names that Python reads as one, both executors keep the first.
    for key, value in parameters.items():
        inputs.setdefault(key, value)
    return inputs


def _as_json(source: object, text: str) -> str:
    """JSON for what Python reads from `text` in source code, without parsing it as such; raises where that differs."""
    if isinstance(source, str):
        if text != text.strip() or not _JSON_AS_IN_PYTHON_RE.fullmatch(text):
            raise ValueError("Python source may read this text in another way than JSON")
        json.loads(text)
        return text
    written = json.dumps(source, allow_nan=False)
    if repr(json.loads(written)) != text:
        raise ValueError("JSON changes this value")
    return written


def _names_standing_alone(code: str) -> dict[str, bool]:
    """The names that are an expression of their own wherever they stand, each with whether it can be read twice."""
    try:
        nodes = list(ast.walk(ast.parse(textwrap.dedent(code))))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {}
    read = _names_read_in(nodes[:1])
    if _NAMESPACE_READERS & read.keys():
        return {}
    read_in_text = _names_read_in(node for node in nodes if isinstance(node, ast.JoinedStr))
    read_again = _names_read_in(part for node in nodes for part in _parts_that_run_again(node))
    return {
        name: count > 1 or name in read_again
        for name, count in Counter(_NAME_RE.findall(code)).items()
        if read[name] == count and name not in read_in_text
    }


def _names_read_in(parts: Iterable[ast.AST]) -> Counter[str]:
    return Counter(
        node.id
        for part in parts
        for node in ast.walk(part)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    )


def _parts_that_run_again(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.While)):
        return [node]
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [node.target, *node.body]
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        first, *others = node.generators
        items = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        return [*items, first.target, *first.ifs, *others]
    return []
