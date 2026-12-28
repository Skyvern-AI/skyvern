"""YAML loading helpers.

PyYAML's default ``SafeLoader`` resolves ISO 8601 strings into Python
``datetime`` / ``date`` objects via the ``tag:yaml.org,2002:timestamp``
implicit resolver. That breaks downstream JSON serialization when users
embed datetime-like strings inside free-form JSON parameter defaults
(e.g. ``"created_at": "2023-10-27T10:00:00Z"``).

``NoDatesSafeLoader`` is a ``SafeLoader`` subclass with the timestamp
resolver removed so such strings stay as plain ``str`` values.
"""

from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from skyvern.forge.sdk.workflow.definition_limits import (
    MAX_WORKFLOW_DEFINITION_GRAPH_VISITS,
    MAX_WORKFLOW_DEFINITION_NUMBER_CHARS,
    MAX_WORKFLOW_DEFINITION_YAML_BYTES,
)

_YAML_NUMBER_TAGS = ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
# Wide enough that safe_dump never folds a title onto a second line.
_YAML_NO_FOLD_WIDTH = 1 << 30


class _WorkflowYAMLDumper(yaml.SafeDumper):
    pass


def _represent_workflow_string(dumper: yaml.SafeDumper, value: str) -> ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


_WorkflowYAMLDumper.add_representer(str, _represent_workflow_string)


def dump_workflow_yaml(parsed: dict[str, Any]) -> str:
    """Serialize a parsed workflow without folding: a wrapped long line reloads as one joined
    string, which corrupts generated code."""
    return yaml.dump(parsed, Dumper=_WorkflowYAMLDumper, sort_keys=False, allow_unicode=True, width=_YAML_NO_FOLD_WIDTH)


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


def _workflow_yaml_size(stream: Any) -> int | None:
    if isinstance(stream, str):
        if len(stream) > MAX_WORKFLOW_DEFINITION_YAML_BYTES:
            return len(stream)
        return len(stream.encode("utf-8"))
    if isinstance(stream, (bytes, bytearray, memoryview)):
        return len(stream)
    return None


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


def _load_no_dates(stream: Any, *, bound_workflow_definition: bool) -> Any:
    if bound_workflow_definition:
        size = _workflow_yaml_size(stream)
        if size is not None and size > MAX_WORKFLOW_DEFINITION_YAML_BYTES:
            raise yaml.YAMLError(
                f"Workflow definition YAML supports at most {MAX_WORKFLOW_DEFINITION_YAML_BYTES} bytes."
            )
    loader = NoDatesSafeLoader(stream)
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


def safe_load_no_dates(stream: Any) -> Any:
    """``yaml.safe_load`` variant that keeps ISO 8601 strings as strings.

    Implemented by constructing ``NoDatesSafeLoader`` directly (the same
    pattern ``yaml.safe_load`` uses internally) instead of calling
    ``yaml.load(...)``. ``NoDatesSafeLoader`` is a ``SafeLoader`` subclass,
    so this is just as safe — but avoiding ``yaml.load`` keeps SAST
    scanners from flagging a false-positive unsafe-deserialization.
    """
    return _load_no_dates(stream, bound_workflow_definition=False)


def safe_load_workflow_definition_no_dates(stream: Any) -> Any:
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
