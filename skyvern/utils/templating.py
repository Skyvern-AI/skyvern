import json
import keyword
import re
from collections.abc import Iterable
from typing import Any, Callable

from jinja2 import StrictUndefined, UndefinedError, meta, nodes
from jinja2.sandbox import ImmutableSandboxedEnvironment, SandboxedEnvironment
from pydantic import BaseModel

# A whole value that is one bare parameter reference. Arbitrary Jinja expressions (e.g. "{{ 7*7 }}") do not match,
# so a secret that merely looks like a template is treated as a literal and never rendered.
_FULL_TEMPLATE_REFERENCE_RE = re.compile(r"\s*\{\{\s*[A-Za-z_][A-Za-z0-9_]*\s*\}\}\s*")


def is_full_template_reference(value: str | None) -> bool:
    """True when the whole value is a single parameter reference (e.g. "{{ my_secret_param }}").

    Used for secret fields where only a real parameter reference may skip encryption:
    a literal password that merely CONTAINS Jinja-looking characters must still be
    encrypted, and must never be rendered as a template.
    """
    return isinstance(value, str) and bool(_FULL_TEMPLATE_REFERENCE_RE.fullmatch(value))


_WHOLE_FIELD_INPUT_RE = re.compile(r"\s*\{\{\s*([^\W\d]\w*)\s*\}\}\s*|([^\W\d]\w*)")


def whole_field_input(value: object) -> str | None:
    """The key of the input that is the whole field ("{{ key }}" or bare), so a blank input makes the field blank."""
    match = _WHOLE_FIELD_INPUT_RE.fullmatch(value) if isinstance(value, str) else None
    return match.group(1) or match.group(2) if match else None


def literal_text(text: str) -> str:
    """Text for a field that is a template, with the braces that a person typed kept from reading as one."""
    return re.sub(r"\{(?=[{%#])", "{ ", text)


class Constants:
    MissingVariablePattern = var_pattern = r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_.\[\]'\"]*)\s*\}\}"


class WorkflowSandboxedEnvironment(SandboxedEnvironment):
    """The sandbox for every template a workflow author writes: of a Pydantic model it reads the fields only."""

    def is_safe_attribute(self, obj: Any, attr: str, value: Any) -> bool:
        if isinstance(obj, BaseModel):
            return attr in type(obj).model_fields
        return super().is_safe_attribute(obj, attr, value)


class ImmutableWorkflowSandboxedEnvironment(WorkflowSandboxedEnvironment, ImmutableSandboxedEnvironment):
    pass


_JINJA_TAG_CLOSERS = {"{%": "%}", "{#": "#}"}


def _jinja_tag_spans(code: str) -> list[tuple[int, int]]:
    """Leftmost non-overlapping `{% ... %}` / `{# ... #}` spans, found in one forward pass.

    Once an opener has no closer after it, no later opener of that kind can close either, so that kind
    is dropped; a regex search would instead rescan to the end from every later opener (quadratic)."""
    spans: list[tuple[int, int]] = []
    next_opener = {opener: code.find(opener) for opener in _JINJA_TAG_CLOSERS}
    position = 0
    while True:
        for opener, index in list(next_opener.items()):
            if index != -1 and index < position:
                next_opener[opener] = code.find(opener, position)
        open_kinds = {opener: index for opener, index in next_opener.items() if index != -1}
        if not open_kinds:
            return spans
        opener = min(open_kinds, key=open_kinds.__getitem__)
        start = open_kinds[opener]
        end = code.find(_JINJA_TAG_CLOSERS[opener], start + len(opener))
        if end == -1:
            del next_opener[opener]
            continue
        position = end + len(_JINJA_TAG_CLOSERS[opener])
        spans.append((start, position))


def _replace_jinja_tags(code: str, replacement: Callable[[str], str]) -> str:
    parts: list[str] = []
    cursor = 0
    for start, end in _jinja_tag_spans(code):
        parts.append(code[cursor:start])
        parts.append(replacement(code[start:end]))
        cursor = end
    parts.append(code[cursor:])
    return "".join(parts)


def mask_jinja_control_blocks(code: str) -> str:
    """Replace each `{% ... %}` block and `{# ... #}` comment in Python source with comment lines, keeping every line number."""
    return _replace_jinja_tags(code, lambda tag: "\n".join("# __JINJA_BLOCK__" for _ in range(tag.count("\n") + 1)))


def strip_jinja_control_blocks(code: str) -> str:
    """Remove each `{% ... %}` block and `{# ... #}` comment from Python source, keeping its newlines so line numbers hold."""
    return _replace_jinja_tags(code, lambda tag: "\n" * tag.count("\n"))


_JINJA_EXPR_OR_STMT_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
_JINJA_STR_LITERAL_PATTERN = r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|"""


def replace_jinja_reference(text: str, old_key: str, new_key: str) -> str:
    """Replaces jinja-style references in a string.

    Handles references anywhere inside ``{{ ... }}`` expressions (including
    mid-expression comparisons/filters) and ``{% ... %}`` statements, while
    leaving plain text, ``{# ... #}`` comments, string literals, attribute
    accesses (``.old_key``), and larger identifiers untouched.

    Args:
        text: The text to search in
        old_key: The key to replace (without braces)
        new_key: The new key to use (without braces)

    Returns:
        The text with references replaced
    """
    if not old_key or old_key == new_key:
        return text

    escaped_old_key = re.escape(old_key)
    token_pattern = re.compile(
        _JINJA_STR_LITERAL_PATTERN
        + rf"(?<![a-zA-Z0-9_.])({escaped_old_key})(?![a-zA-Z0-9_])"
    )

    def _replace_in_tag(tag_match: re.Match[str]) -> str:
        tag = tag_match.group(0)
        open_delim = tag[:2]
        close_delim = tag[-2:]
        inner = tag[2:-2]

        def _replace_token(tok_match: re.Match[str]) -> str:
            if tok_match.group(1) is None:
                return tok_match.group(0)
            return new_key

        return f"{open_delim}{token_pattern.sub(_replace_token, inner)}{close_delim}"

    return _JINJA_EXPR_OR_STMT_RE.sub(_replace_in_tag, text)


def get_missing_variables(template_source: str, template_data: dict) -> set[str]:
    # quick check - catch top-level undefineds. Sandboxed so that rendering
    # untrusted source below cannot reach attribute-access SSTI gadgets
    # (e.g. {{ ''.__class__.__mro__ }}) — SandboxedEnvironment raises SecurityError.
    env = WorkflowSandboxedEnvironment(undefined=StrictUndefined)
    ast = env.parse(template_source)
    undeclared_vars = meta.find_undeclared_variables(ast)
    missing_vars = undeclared_vars - set(template_data.keys())

    # nested undefined won't be caught; let's check for those
    if not missing_vars:
        # try rendering to catch nested undefineds (dotted attributes, list/dict access)
        try:
            template = env.from_string(template_source)
            template.render(template_data)
        except UndefinedError:
            # matches: {{ var }}, {{ var.attr }}, {{ var[0] }}, {{ var['key'] }}, {{ var.attr[0] }}
            matches = re.findall(Constants.MissingVariablePattern, template_source)

            for match in matches:
                root = match.split("[")[0].split(".")[0]

                # just check if the 'root' of the variable exists in the provided data
                # if it does, add the whole match as missing
                if root in template_data:
                    missing_vars.add(match)

            if not missing_vars:
                raise  # re-raise if we couldn't determine missing vars

    return missing_vars


def get_jinja_template_variable_roots(template_source: str, env: SandboxedEnvironment | None = None) -> set[str]:
    """Return undeclared Jinja names used by a template without rendering it. ``env`` adds the filters that it knows."""
    env = env.overlay() if env else SandboxedEnvironment(undefined=StrictUndefined)
    env.globals = {}
    return meta.find_undeclared_variables(env.parse(template_source))


def get_jinja_template_variable_roots_in_value(value: Any) -> set[str]:
    if isinstance(value, str):
        return get_jinja_template_variable_roots(value)
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*(get_jinja_template_variable_roots_in_value(item) for item in items))


def get_caller_supplied_workflow_parameter_keys(parameters: Iterable[object]) -> set[str]:
    """Return workflow inputs whose defaults cannot source values from runtime outputs."""
    workflow_parameters: dict[str, object] = {}
    for parameter in parameters:
        key = getattr(parameter, "key", None)
        if getattr(parameter, "parameter_type", None) == "workflow" and isinstance(key, str):
            workflow_parameters[key] = parameter
    dependencies: dict[str, set[str]] = {}
    safe_keys: set[str] = set()

    for key, parameter in workflow_parameters.items():
        default_value = getattr(parameter, "default_value", None)
        if default_value is None:
            safe_keys.add(key)
            continue
        try:
            roots = get_jinja_template_variable_roots_in_value(default_value)
        except Exception:
            continue
        if roots <= workflow_parameters.keys():
            dependencies[key] = roots

    while True:
        newly_safe = {key for key, roots in dependencies.items() if roots <= safe_keys}
        if newly_safe <= safe_keys:
            return safe_keys
        safe_keys.update(newly_safe)


class TransformedPlaceholderError(ValueError):
    pass


def reject_jinja_transformations_on_variable(
    template_source: str,
    variable_name: str,
    env: SandboxedEnvironment | None = None,
) -> None:
    """Require a delayed placeholder to be emitted as a standalone interpolation."""
    ast = (env or SandboxedEnvironment()).parse(template_source)
    direct_interpolations = {
        id(expression)
        for output in ast.find_all(nodes.Output)
        for expression in output.nodes
        if isinstance(expression, nodes.Name) and expression.name == variable_name
    }
    if any(
        variable.name == variable_name and id(variable) not in direct_interpolations
        for variable in ast.find_all(nodes.Name)
    ):
        raise TransformedPlaceholderError(f"The {variable_name} placeholder must be used without Jinja transformations")


MAX_AVAILABLE_KEYS = 200
MAX_AVAILABLE_KEY_LENGTH = 128
MAX_AVAILABLE_PATH_LENGTH = 512
_JINJA_RESERVED = frozenset(word.lower() for word in keyword.kwlist) | {"true", "false", "none"}


def _extend_path(path: str, segment: str | int) -> str | None:
    """``path`` extended by one segment, written so Jinja resolves it back to that segment, or None
    when no renderable form exists: an over-long key, or a non-identifier with no root to subscript.
    A segment that also names a dict attribute (``items``, ``keys``) is subscripted, because dotted
    access would resolve to the bound method instead of the value."""
    if isinstance(segment, int):
        return f"{path}[{segment}]" if path else None
    if len(segment) > MAX_AVAILABLE_KEY_LENGTH:
        return None
    if segment.isidentifier() and segment.lower() not in _JINJA_RESERVED:
        if not path:
            return segment
        # hasattr applies to dotted access on a dict, not to a top-level binding of the same name.
        if not hasattr(dict, segment):
            return f"{path}.{segment}"
    return f"{path}[{json.dumps(segment)}]" if path else None


def _flatten_reference_chain(node: nodes.Node) -> tuple[str, list[str | int]] | None:
    segments: list[str | int] = []
    while isinstance(node, (nodes.Getattr, nodes.Getitem)):
        if isinstance(node, nodes.Getattr):
            segments.append(node.attr)
        else:
            arg = node.arg
            if not isinstance(arg, nodes.Const) or not isinstance(arg.value, (str, int)):
                return None
            segments.append(arg.value)
        node = node.node
    if not isinstance(node, nodes.Name):
        return None
    segments.reverse()
    return node.name, segments


def _descend(data: dict[str, Any], root: str, segments: list[str | int]) -> tuple[str, Any]:
    current: Any = data
    path = ""
    for segment in [root, *segments]:
        if isinstance(current, dict) and segment in current:
            descended = current[segment]
        elif isinstance(current, list) and isinstance(segment, int) and -len(current) <= segment < len(current):
            descended = current[segment]
        else:
            return path, current
        extended = _extend_path(path, segment)
        if extended is None:
            return path, current
        path, current = extended, descended
    return path, current


def get_available_keys(template_source: str, template_data: dict[str, Any]) -> list[str]:
    """Reference paths a failing reference in ``template_source`` could have used: one path per key
    of the dict each dotted chain landed on, then the top-level bindings, each written so that
    pasting it into ``{{ }}`` resolves to that key's value. A bare key name is not published: the
    reader cannot tell it from a top-level binding, and pasting it renders nothing. Values are never
    included, but a key of a parsed file or an extracted object is itself run data, so the result is
    bounded in count and in path length rather than treated as free of customer content."""
    reachable: set[str] = set()
    roots: set[str] = set()

    def add(into: set[str], entry: str | None) -> None:
        if entry and len(entry) <= MAX_AVAILABLE_PATH_LENGTH:
            into.add(entry)

    def published() -> list[str]:
        # Paths under the failing reference answer it; top-level names only say what else exists.
        return (sorted(reachable) + sorted(roots - reachable))[:MAX_AVAILABLE_KEYS]

    try:
        for key in template_data:
            if isinstance(key, str):
                add(roots, _extend_path("", key))
        ast = SandboxedEnvironment().parse(template_source)
        chains = list(ast.find_all((nodes.Getattr, nodes.Getitem)))
        nested = {id(chain.node) for chain in chains}
        for chain in chains:
            if id(chain) in nested:
                continue
            flattened = _flatten_reference_chain(chain)
            if flattened is None:
                continue
            path, resolved = _descend(template_data, *flattened)
            if path and isinstance(resolved, dict):
                for key in resolved:
                    # An int key is subscripted as an int; coercing it to a string key would not resolve.
                    if isinstance(key, str) or (isinstance(key, int) and not isinstance(key, bool)):
                        add(reachable, _extend_path(path, key))
    except Exception:
        return published()
    return published()
