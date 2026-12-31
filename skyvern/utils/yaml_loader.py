"""YAML loading helpers.

PyYAML's default ``SafeLoader`` resolves ISO 8601 strings into Python
``datetime`` / ``date`` objects via the ``tag:yaml.org,2002:timestamp``
implicit resolver. That breaks downstream JSON serialization when users
embed datetime-like strings inside free-form JSON parameter defaults
(e.g. ``"created_at": "2023-10-27T10:00:00Z"``).

``NoDatesSafeLoader`` is a ``SafeLoader`` subclass with the timestamp
resolver removed so such strings stay as plain ``str`` values.
"""

import pickle
import re
from collections.abc import Callable
from contextlib import suppress
from hashlib import sha256
from threading import Lock
from typing import Any, TypeVar

import yaml
from cachetools import LRUCache, cached
from yaml.composer import Composer
from yaml.constructor import SafeConstructor
from yaml.emitter import ScalarAnalysis
from yaml.events import CollectionStartEvent, ScalarEvent
from yaml.nodes import CollectionNode, MappingNode, Node, ScalarNode, SequenceNode
from yaml.representer import SafeRepresenter
from yaml.resolver import Resolver
from yaml.tokens import TagToken, Token

from skyvern.forge.sdk.workflow.definition_limits import (
    MAX_WORKFLOW_DEFINITION_GRAPH_VISITS,
    MAX_WORKFLOW_DEFINITION_NUMBER_CHARS,
    MAX_WORKFLOW_DEFINITION_YAML_BYTES,
)

if yaml.__with_libyaml__:
    from yaml.cyaml import CParser, CSafeDumper  # type: ignore[attr-defined]

_T = TypeVar("_T")

_YAML_NUMBER_TAGS = ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
# Wide enough that safe_dump never folds a title onto a second line.
_YAML_NO_FOLD_WIDTH = 1 << 30
_YAML_KEY_BYTES_WRITTEN_ALIKE = 120


class _WorkflowYAMLDumper(yaml.SafeDumper):
    pass


def _represent_workflow_string(dumper: SafeRepresenter, value: str) -> ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


_WorkflowYAMLDumper.add_representer(str, _represent_workflow_string)

if yaml.__with_libyaml__:

    class _LibyamlWorkflowYAMLDumper(CSafeDumper):
        def represent_mapping(self, tag: str, mapping: Any, flow_style: bool | None = None) -> MappingNode:
            # The two writers disagree on which empty, long or unprintable keys fit on the line of their value.
            for key in mapping:
                if isinstance(key, str) and not (
                    key.isprintable() and 0 < len(key.encode()) <= _YAML_KEY_BYTES_WRITTEN_ALIKE
                ):
                    raise yaml.YAMLError("Left to PyYAML's writer.")
            return super().represent_mapping(tag, mapping, flow_style)

    _LibyamlWorkflowYAMLDumper.add_representer(str, _represent_workflow_string)


def dump_workflow_yaml(parsed: dict[str, Any]) -> str:
    """Serialize a parsed workflow without folding: a wrapped long line reloads as one joined
    string, which corrupts generated code."""
    if yaml.__with_libyaml__:
        with suppress(UnicodeEncodeError, yaml.YAMLError):
            text = _dump_workflow_yaml(parsed, _LibyamlWorkflowYAMLDumper)
            # libyaml writes text holding an emoji or U+0085 as one escaped line, and ends some documents with "...".
            if "\\U" not in text and "\\N" not in text and not text.endswith("...\n"):
                return text
    return _dump_workflow_yaml(parsed, _WorkflowYAMLDumper)


def _dump_workflow_yaml(parsed: dict[str, Any], dumper: type[SafeRepresenter]) -> str:
    return yaml.dump(parsed, Dumper=dumper, sort_keys=False, allow_unicode=True, width=_YAML_NO_FOLD_WIDTH)


_NOT_PRINTABLE_ASCII_OR_NEWLINE = re.compile(r"[^\n\x20-\x7e]")
_SPACE_OR_ESCAPED = re.compile(r"""[ "\\]|[^\x20-\x7e]""")


def _double_quoted_escape(char: str) -> str:
    if char in yaml.SafeDumper.ESCAPE_REPLACEMENTS:
        return "\\" + yaml.SafeDumper.ESCAPE_REPLACEMENTS[char]
    if char <= "\xff":
        return f"\\x{ord(char):02X}"
    return f"\\u{ord(char):04X}" if char <= "\uffff" else f"\\U{ord(char):08X}"


class _FastSafeDumper(yaml.SafeDumper):
    """Writes the same text as yaml.SafeDumper, with regex searches in place of its two per-character loops.
    libyaml's dumper is no substitute: it folds long quoted lines at other places."""

    def analyze_scalar(self, scalar: str) -> ScalarAnalysis:
        if self.allow_unicode or "\n" not in scalar:
            return super().analyze_scalar(scalar)
        only_double_quoted = " \n" in scalar or _NOT_PRINTABLE_ASCII_OR_NEWLINE.search(scalar) is not None
        return ScalarAnalysis(
            scalar=scalar,
            empty=False,
            multiline=True,
            allow_flow_plain=False,
            allow_block_plain=False,
            allow_single_quoted=not only_double_quoted and "\n " not in scalar,
            allow_double_quoted=True,
            allow_block=not only_double_quoted and not scalar.endswith(" "),
        )

    def write_double_quoted(self, text: str, split: bool = True) -> None:
        indent = self.indent or 0
        if self.allow_unicode or self.encoding or indent >= self.best_width:
            super().write_double_quoted(text, split)
            return
        self.write_indicator('"', True)
        width = self.best_width if split else float("inf")
        line_break = "\\" + self.best_line_break + " " * indent
        pieces: list[str] = []
        column, start, last = self.column, 0, len(text) - 1
        for match in _SPACE_OR_ESCAPED.finditer(text):
            end = match.start()
            if match[0] == " ":
                if 0 < end < last and column + end - start > width:
                    pieces += [text[start:end], line_break, "\\"]
                    column, start = indent + 1, end
                continue
            escape = _double_quoted_escape(match[0])
            pieces += [text[start:end], escape]
            column += end - start + len(escape)
            start = end + 1
            # PyYAML allows one column over the width here, then breaks before the next character if it is a plain one.
            if (0 < end < last and column - 1 > width) or (
                start < last and column > width and not _SPACE_OR_ESCAPED.match(text, start)
            ):
                pieces.append(line_break)
                column = indent
                if text[start] == " ":
                    pieces.append("\\")
                    column += 1
        pieces.append(text[start:])
        self.stream.write("".join(pieces))
        self.column = column + len(text) - start
        self.whitespace = False
        self.indention = False
        self.write_indicator('"', False)


def dump_escaped_yaml(data: object) -> str:
    """``yaml.safe_dump(data, sort_keys=False)``, several times faster on large documents."""
    return yaml.dump(data, Dumper=_FastSafeDumper, sort_keys=False)


class NoDatesSafeLoader(yaml.SafeLoader):
    """SafeLoader that does not auto-convert ISO 8601 strings to datetime."""

    _workflow_merge_visits: int | None = None
    _workflow_composed_nodes: int | None = None
    _workflow_flattened_mappings: set[int]

    def _charge_workflow_merge_visits(self, count: int) -> None:
        visits = getattr(self, "_workflow_merge_visits", None)
        if visits is None:
            return
        visits += count
        self._workflow_merge_visits = visits
        if visits > MAX_WORKFLOW_DEFINITION_GRAPH_VISITS:
            raise yaml.YAMLError(
                f"Workflow definition YAML supports at most {MAX_WORKFLOW_DEFINITION_GRAPH_VISITS} graph visits."
            )

    # Any passes with both: types-PyYAML declares "Node | None" here before 6.0.12.20261223 and "Node" since then.
    def compose_node(self, parent: Node | None, index: Any) -> Any:
        # The graph-visit check runs on the finished tree, so without this a large input of tiny nodes is built first.
        if self._workflow_composed_nodes is None:
            return super().compose_node(parent, index)
        self._workflow_composed_nodes += 1
        if self._workflow_composed_nodes > MAX_WORKFLOW_DEFINITION_GRAPH_VISITS:
            raise yaml.YAMLError(
                f"Workflow definition YAML supports at most {MAX_WORKFLOW_DEFINITION_GRAPH_VISITS} graph visits."
            )
        node = super().compose_node(parent, index)
        # PyYAML builds a base-60 integer (1:30:30) in time quadratic in its length.
        if (
            isinstance(node, ScalarNode)
            and node.tag in _YAML_NUMBER_TAGS
            and len(node.value) > MAX_WORKFLOW_DEFINITION_NUMBER_CHARS
        ):
            raise yaml.YAMLError(
                f"Workflow definition YAML supports numbers of at most {MAX_WORKFLOW_DEFINITION_NUMBER_CHARS} characters."
            )
        return node

    def _flatten_mapping_once(self, node: MappingNode) -> None:
        merge: list[Any] = []
        index = 0
        while index < len(node.value):
            key_node, value_node = node.value[index]
            if key_node.tag == "tag:yaml.org,2002:merge":
                del node.value[index]
                if isinstance(value_node, MappingNode):
                    self._charge_workflow_merge_visits(len(value_node.value))
                    merge.extend(value_node.value)
                elif isinstance(value_node, SequenceNode):
                    submerge: list[list[Any]] = []
                    for subnode in value_node.value:
                        if not isinstance(subnode, MappingNode):
                            raise yaml.YAMLError("Workflow definition YAML merge values must be mappings.")
                        self._charge_workflow_merge_visits(len(subnode.value))
                        submerge.append(subnode.value)
                    submerge.reverse()
                    for value in submerge:
                        merge.extend(value)
                else:
                    raise yaml.YAMLError("Workflow definition YAML merge values must be mappings.")
            elif key_node.tag == "tag:yaml.org,2002:value":
                key_node.tag = "tag:yaml.org,2002:str"
                index += 1
            else:
                index += 1
        if merge:
            node.value = merge + node.value

    def flatten_mapping(self, node: MappingNode) -> None:
        if getattr(self, "_workflow_merge_visits", None) is None:
            super().flatten_mapping(node)
            return

        flattened: set[int] = self._workflow_flattened_mappings
        active: set[int] = set()
        pending: list[tuple[bool, MappingNode]] = [(True, node)]
        while pending:
            entering, current = pending.pop()
            identity = id(current)
            if not entering:
                self._flatten_mapping_once(current)
                active.remove(identity)
                flattened.add(identity)
                continue
            if identity in flattened:
                continue
            if identity in active:
                raise yaml.YAMLError("Workflow definition YAML contains a recursive YAML merge alias.")
            active.add(identity)
            self._charge_workflow_merge_visits(len(current.value))
            pending.append((False, current))
            dependencies: list[MappingNode] = []
            for key_node, value_node in current.value:
                if key_node.tag != "tag:yaml.org,2002:merge":
                    continue
                if isinstance(value_node, MappingNode):
                    dependencies.append(value_node)
                elif isinstance(value_node, SequenceNode):
                    dependencies.extend(subnode for subnode in value_node.value if isinstance(subnode, MappingNode))
            pending.extend((True, dependency) for dependency in reversed(dependencies))


# Remove the implicit timestamp resolver from this loader only, leaving
# the global yaml.SafeLoader untouched.
NoDatesSafeLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


if yaml.__with_libyaml__:

    class _LibyamlNoDatesSafeLoader(NoDatesSafeLoader):
        """NoDatesSafeLoader fed by libyaml's parser, about 10x faster. Composing stays in Python: libyaml's own
        composer skips the workflow limits and crashes the process on deeply nested input."""

        def __init__(self, stream: str) -> None:
            parser = CParser(stream)
            Composer.__init__(self)
            SafeConstructor.__init__(self)
            Resolver.__init__(self)
            self.check_event = parser.check_event  # type: ignore[method-assign]
            self.peek_event = parser.peek_event  # type: ignore[method-assign]
            self.get_event = parser.get_event  # type: ignore[method-assign]

        def compose_node(self, parent: Node | None, index: Any) -> Any:
            # The two parsers disagree on some "!" tags, and in a flow collection on some "?", such as "[a?, b]", and on
            # where an empty value stands.
            event = self.peek_event()  # type: ignore[no-untyped-call]
            in_flow = isinstance(parent, CollectionNode) and parent.flow_style
            if (isinstance(event, (ScalarEvent, CollectionStartEvent)) and event.tag and event.tag.startswith("!")) or (
                in_flow
                and isinstance(event, ScalarEvent)
                and not event.style
                and (not event.value or "?" in event.value)
            ):
                raise yaml.YAMLError("Left to PyYAML's parser.")
            return super().compose_node(parent, index)


def _workflow_yaml_size(stream: str | bytes) -> int:
    if isinstance(stream, str):
        if len(stream) > MAX_WORKFLOW_DEFINITION_YAML_BYTES:
            return len(stream)
        return len(stream.encode("utf-8"))
    return len(stream)


def _ensure_bounded_yaml_graph(value: object) -> None:
    visits = 0
    text_chars = 0
    active_containers: set[int] = set()
    pending: list[tuple[bool, object]] = [(True, value)]
    while pending:
        entering, current = pending.pop()
        if not entering:
            active_containers.remove(id(current))
            continue
        visits += 1
        if visits > MAX_WORKFLOW_DEFINITION_GRAPH_VISITS:
            raise yaml.YAMLError(
                f"Workflow definition YAML supports at most {MAX_WORKFLOW_DEFINITION_GRAPH_VISITS} graph visits."
            )
        if isinstance(current, str):
            # An alias repeats its scalar for free in the source but not when the definition is serialized.
            text_chars += len(current)
            if text_chars > MAX_WORKFLOW_DEFINITION_YAML_BYTES:
                raise yaml.YAMLError(
                    f"Workflow definition YAML expands to more than {MAX_WORKFLOW_DEFINITION_YAML_BYTES} characters of text."
                )
        if not isinstance(current, (dict, list)):
            continue
        identity = id(current)
        if identity in active_containers:
            raise yaml.YAMLError("Workflow definition YAML contains a recursive YAML alias.")
        active_containers.add(identity)
        pending.append((False, current))
        children = [child for pair in current.items() for child in pair] if isinstance(current, dict) else current
        pending.extend((True, child) for child in reversed(children))


def _load_no_dates(stream: str | bytes, *, bound_workflow_definition: bool) -> Any:
    if bound_workflow_definition:
        if _workflow_yaml_size(stream) > MAX_WORKFLOW_DEFINITION_YAML_BYTES:
            raise yaml.YAMLError(
                f"Workflow definition YAML supports at most {MAX_WORKFLOW_DEFINITION_YAML_BYTES} bytes."
            )
    if isinstance(stream, str):
        # Pickling can recurse deeper than parsing does, for example along a long chain of aliases.
        with suppress(RecursionError):
            return pickle.loads(_pickled_document(stream, bound_workflow_definition))
    return _parse_no_dates(stream, bound_workflow_definition)


# Recently parsed documents, because callers often parse the same text again. Pickled, so each gets its own copy to edit.
@cached(
    LRUCache(maxsize=32 * 1024 * 1024, getsizeof=len),
    key=lambda text, bound: (bound, sha256(text.encode("utf-8", "surrogatepass")).digest()),
    lock=Lock(),
)
def _pickled_document(text: str, bound_workflow_definition: bool) -> bytes:
    return pickle.dumps(_parse_no_dates(text, bound_workflow_definition))


def _parse_no_dates(stream: str | bytes, bound_workflow_definition: bool) -> Any:
    return _read_libyaml_first(stream, lambda loader: _construct_document(loader, bound_workflow_definition))


# A comment right after a block scalar's header ("|#"): libyaml accepts it and PyYAML does not.
_BLOCK_HEADER_COMMENT = re.compile(r"(?:^|\s)[|>][-+0-9]*#")


def _libyaml_reads_alike(text: str) -> bool:
    # libyaml also accepts tabs and "%YAML 1.1#" lines that PyYAML rejects, and miscounts positions after a byte order
    # mark.
    return (
        yaml.__with_libyaml__
        and "\t" not in text
        and "%YAML" not in text
        and "\ufeff" not in text
        and not _BLOCK_HEADER_COMMENT.search(text)
    )


def _read_libyaml_first(stream: str | bytes, read: Callable[[NoDatesSafeLoader], _T]) -> _T:
    if isinstance(stream, str) and _libyaml_reads_alike(stream):
        try:
            return read(_LibyamlNoDatesSafeLoader(stream))
        except Exception:
            # Read again below, so users and the model see PyYAML's error text and position.
            pass
    return read(NoDatesSafeLoader(stream))


def compose_no_dates(text: str) -> Node | None:
    """The document's nodes, with PyYAML's marks."""
    if not text.endswith("\n"):
        # libyaml marks the end of such a text one line further down.
        return NoDatesSafeLoader(text).get_single_node()
    return _read_libyaml_first(text, lambda loader: loader.get_single_node())


def scan_tokens(text: str) -> list[Token]:
    """The text's tokens, with PyYAML's marks on every scalar."""
    if _libyaml_reads_alike(text):
        with suppress(yaml.YAMLError, UnicodeEncodeError):
            tokens = list(yaml.scan(text, Loader=CParser))  # type: ignore[arg-type]
            # The two parsers end some "!" tags at different places.
            if not any(isinstance(token, TagToken) for token in tokens):
                return tokens
    return list(yaml.scan(text, Loader=yaml.BaseLoader))


def _construct_document(loader: NoDatesSafeLoader, bound_workflow_definition: bool) -> Any:
    if bound_workflow_definition:
        loader._workflow_merge_visits = 0
        loader._workflow_composed_nodes = 0
        loader._workflow_flattened_mappings = set()
    try:
        parsed = loader.get_single_data()
    except RecursionError as exc:
        if not bound_workflow_definition:
            raise
        raise yaml.YAMLError("Workflow definition YAML nesting is too deep.") from exc
    finally:
        loader.dispose()  # type: ignore[no-untyped-call]
    if bound_workflow_definition:
        _ensure_bounded_yaml_graph(parsed)
    return parsed


def safe_load_no_dates(stream: str | bytes) -> Any:
    """``yaml.safe_load`` variant that keeps ISO 8601 strings as strings.

    Implemented by constructing ``NoDatesSafeLoader`` directly (the same
    pattern ``yaml.safe_load`` uses internally) instead of calling
    ``yaml.load(...)``. ``NoDatesSafeLoader`` is a ``SafeLoader`` subclass,
    so this is just as safe — but avoiding ``yaml.load`` keeps SAST
    scanners from flagging a false-positive unsafe-deserialization.
    """
    return _load_no_dates(stream, bound_workflow_definition=False)


def safe_load_workflow_definition_no_dates(stream: str | bytes) -> Any:
    """Load workflow-definition YAML with bounded construction and graph traversal."""
    return _load_no_dates(stream, bound_workflow_definition=True)


def format_yaml_error(exc: yaml.YAMLError) -> str:
    """Build a user-actionable detail string from a PyYAML parse error.

    ``MarkedYAMLError`` (parent of ScannerError/ParserError/ComposerError) carries
    a ``problem`` description plus 1-indexed-friendly line/column marks. Plain
    ``yaml.YAMLError`` instances fall back to ``str(exc)``.
    """
    if isinstance(exc, yaml.MarkedYAMLError):
        problem = (exc.problem or "could not parse YAML").strip()
        parts = [f"Invalid YAML: {problem}"]
        if exc.problem_mark is not None:
            parts.append(f"at line {exc.problem_mark.line + 1}, column {exc.problem_mark.column + 1}")
        if exc.context and exc.context_mark is not None:
            parts.append(
                f"({exc.context.strip()} at line {exc.context_mark.line + 1}, column {exc.context_mark.column + 1})"
            )
        return " ".join(parts)
    message = str(exc).strip()
    return f"Invalid YAML: {message}" if message else "Invalid YAML"
