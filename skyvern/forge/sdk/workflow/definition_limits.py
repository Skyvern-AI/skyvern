from __future__ import annotations

import re
import string
import textwrap
from collections.abc import Iterable, Mapping
from typing import Any, Never

from jinja2 import (
    TemplateError,
    TemplateSyntaxError,
    Undefined,
    UndefinedError,
    nodes,
    pass_environment,
    pass_eval_context,
)
from jinja2.filters import do_center, do_indent, do_replace, make_attrgetter
from jinja2.runtime import Context

from skyvern.utils.templating import WorkflowSandboxedEnvironment

MAX_WORKFLOW_DEFINITION_YAML_BYTES = 2_500_000
MAX_WORKFLOW_DEFINITION_GRAPH_VISITS = 10_000
MAX_WORKFLOW_DEFINITION_NUMBER_CHARS = 1_000
MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES = 4_096
MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH = 64


class WorkflowDefinitionLimitError(ValueError):
    pass


_MISSING = object()
_MAX_FLOAT_FORMAT_OVERHEAD = 400
_PERCENT_FORMAT_FIELD = re.compile(
    r"%(?:\((?P<key>[^)]*)\))?[-#0 +]*(?P<width>\*|\d+)?(?:\.(?P<precision>\*|\d+))?"
    r"[hlL]?(?P<conversion>[diouxXeEfFgGcrsa%])"
)


def _raise_identity_limit() -> Never:
    raise WorkflowDefinitionLimitError(
        f"Rendered workflow identity supports at most {MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES} bytes."
    )


def _ensure_bounded_size(size: int) -> None:
    if size > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
        _raise_identity_limit()


def _bounded_identity_value(value: object) -> object:
    _ensure_bounded_size(len(str(value).encode("utf-8")))
    return value


def _ensure_bounded_replace(value: str, old: str, new: str, count: int | None) -> None:
    replacements = len(value) + 1 if not old else value.count(old)
    if count is not None and count >= 0:
        replacements = min(replacements, count)
    rendered_size = len(value.encode("utf-8")) + replacements * (len(new.encode("utf-8")) - len(old.encode("utf-8")))
    _ensure_bounded_size(rendered_size)


@pass_eval_context
def _bounded_replace_filter(eval_context: Any, value: Any, old: Any, new: Any, count: int | None = None) -> str:
    value_text = _bounded_text(value)
    old_text = _bounded_text(old)
    new_text = _bounded_text(new)
    _ensure_bounded_replace(value_text, old_text, new_text, count)
    return do_replace(eval_context, value_text, old_text, new_text, count)


def _capped_repr_size(value: object, depth: int = 0, seen: set[int] | None = None) -> int:
    if depth > MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH:
        return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
            return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
        return len(repr(value).encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        if len(value) > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
            return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
        return len(repr(value).encode("utf-8"))
    if isinstance(value, int) and value.bit_length() > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES * 8:
        return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
    if value is None or isinstance(value, (bool, int, float)):
        return len(repr(value).encode("utf-8"))
    if not isinstance(value, (list, tuple, dict)):
        return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
    seen = set() if seen is None else seen
    if id(value) in seen:
        return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
    seen.add(id(value))
    try:
        total = 2
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for index, (key, item) in enumerate(items):
            if index:
                total += 2
            if isinstance(value, dict):
                total += _capped_repr_size(key, depth + 1, seen) + 2
            total += _capped_repr_size(item, depth + 1, seen)
            if total > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
                return MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES + 1
        if isinstance(value, tuple) and len(value) == 1:
            total += 1
        return total
    finally:
        seen.remove(id(value))


def _bounded_text(value: object, conversion: str = "s") -> str:
    if isinstance(value, str):
        text = repr(value) if conversion == "r" else ascii(value) if conversion == "a" else value
    elif isinstance(value, Undefined):
        text = str(value)
    else:
        if isinstance(value, (list, tuple, dict)) and _capped_repr_size(value) > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
            _raise_identity_limit()
        if isinstance(value, int) and value.bit_length() > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES * 8:
            _raise_identity_limit()
        if not isinstance(value, (bytes, bytearray, bool, int, float, type(None), list, tuple, dict)):
            _raise_identity_limit()
        text = repr(value) if conversion == "r" else ascii(value) if conversion == "a" else str(value)
    _ensure_bounded_size(len(text.encode("utf-8")))
    return text


def _format_value_size(value: object, conversion: str = "s") -> int:
    text_size = len(_bounded_text(value, conversion).encode("utf-8"))
    return max(text_size, value.bit_length()) if isinstance(value, int) else text_size


def _ensure_bounded_percent_format(source: str, values: object) -> None:
    positional = list(values) if isinstance(values, tuple) else [values]
    mapping = values if isinstance(values, Mapping) else None
    argument_index = 0
    total = 0
    position = 0

    def consume_argument() -> object:
        nonlocal argument_index
        if argument_index >= len(positional):
            _raise_identity_limit()
        value = positional[argument_index]
        argument_index += 1
        return value

    for match in _PERCENT_FORMAT_FIELD.finditer(source):
        literal = source[position : match.start()]
        if "%" in literal:
            _raise_identity_limit()
        total += len(literal.encode("utf-8"))
        position = match.end()
        conversion = match.group("conversion")
        if conversion == "%":
            total += 1
            continue

        width_token = match.group("width")
        precision_token = match.group("precision")
        width_value = consume_argument() if width_token == "*" else width_token
        precision_value = consume_argument() if precision_token == "*" else precision_token
        if width_value is not None and not isinstance(width_value, (str, int)):
            _raise_identity_limit()
        if precision_value is not None and not isinstance(precision_value, (str, int)):
            _raise_identity_limit()
        width = abs(int(width_value)) if width_value is not None else 0
        precision = int(precision_value) if precision_value is not None else None

        key = match.group("key")
        if key is not None:
            if mapping is None or key not in mapping:
                _raise_identity_limit()
            value = mapping[key]
        else:
            value = consume_argument()

        if conversion in {"s", "r", "a"}:
            text = _bounded_text(value, conversion)
            if precision is not None and precision >= 0:
                text = text[:precision]
            field_size = len(text.encode("utf-8")) + max(width - len(text), 0)
        elif conversion == "c":
            if isinstance(value, int):
                try:
                    text = chr(value)
                except ValueError:
                    _raise_identity_limit()
            elif isinstance(value, str) and len(value) == 1:
                text = value
            else:
                _raise_identity_limit()
            field_size = len(text.encode("utf-8")) + max(width - 1, 0)
        else:
            field_size = _format_value_size(value)
            if precision is not None and precision >= 0:
                field_size = max(field_size, precision + _MAX_FLOAT_FORMAT_OVERHEAD)
            field_size = max(width, field_size)
        total += field_size
        _ensure_bounded_size(total)

    remainder = source[position:]
    if "%" in remainder:
        _raise_identity_limit()
    _ensure_bounded_size(total + len(remainder.encode("utf-8")))


def _ensure_bounded_brace_format(source: str, args: tuple[object, ...], kwargs: Mapping[str, object]) -> None:
    _ensure_bounded_size(len(source.encode("utf-8")))
    total = 0
    auto_index = 0

    def resolve_field(field_name: str) -> object:
        nonlocal auto_index
        root_name = re.split(r"[.\[]", field_name, maxsplit=1)[0]
        if not root_name:
            value = args[auto_index]
            auto_index += 1
            return value
        if root_name.isdigit():
            return args[int(root_name)]
        return kwargs[root_name]

    try:
        fields = string.Formatter().parse(source)
        for literal, field_name, format_spec, conversion in fields:
            total += len(literal.encode("utf-8"))
            if field_name is None:
                continue
            format_spec = format_spec or ""
            value = resolve_field(field_name)
            dynamic_width = 0
            dynamic_fill_size = 1
            if "{" in format_spec or "}" in format_spec:
                for _, nested_name, nested_spec, nested_conversion in string.Formatter().parse(format_spec):
                    if nested_name is None:
                        continue
                    if nested_spec:
                        _raise_identity_limit()
                    nested_text = _bounded_text(resolve_field(nested_name), nested_conversion or "s")
                    if nested_text.lstrip("+-").isdigit():
                        dynamic_width = max(dynamic_width, abs(int(nested_text)))
                    else:
                        dynamic_fill_size = max(dynamic_fill_size, len(nested_text.encode("utf-8")))

            value_text = _bounded_text(value, conversion or "s")
            value_size = (
                max(len(value_text.encode("utf-8")), value.bit_length())
                if isinstance(value, int)
                else len(value_text.encode("utf-8"))
            )

            before_precision, separator, after_precision = format_spec.partition(".")
            width_match = re.search(r"\d+", before_precision)
            precision_match = re.match(r"\d+", after_precision) if separator else None
            width = max(int(width_match.group()) if width_match else 0, dynamic_width)
            precision = int(precision_match.group()) if precision_match else 0
            if precision and (isinstance(value, str) or conversion in {"s", "r", "a"}):
                value_text = value_text[:precision]
                value_size = len(value_text.encode("utf-8"))
            fill_size = max(
                len(format_spec[0].encode("utf-8")) if len(format_spec) > 1 and format_spec[1] in "<>=^" else 1,
                dynamic_fill_size,
            )
            padded_size = value_size + max(width - len(value_text), 0) * fill_size
            precision_size = (
                value_size + precision + _MAX_FLOAT_FORMAT_OVERHEAD
                if precision and not isinstance(value, str) and conversion not in {"s", "r", "a"}
                else value_size
            )
            total += max(
                value_size,
                padded_size,
                precision_size,
            )
            _ensure_bounded_size(total)
        _ensure_bounded_size(total)
    except (IndexError, KeyError, ValueError):
        _raise_identity_limit()


def _ensure_bounded_padding(value: str, width: int, fill: str = " ") -> None:
    if len(fill) != 1:
        return
    size = len(value.encode("utf-8")) + max(width - len(value), 0) * len(fill.encode("utf-8"))
    _ensure_bounded_size(size)


def _ensure_bounded_translate(value: str, table: Any) -> None:
    total = 0
    for character in value:
        try:
            replacement = table[ord(character)]
        except LookupError:
            replacement = character
        if replacement is None:
            continue
        if isinstance(replacement, int):
            try:
                replacement = chr(replacement)
            except ValueError:
                _raise_identity_limit()
        if not isinstance(replacement, str):
            _raise_identity_limit()
        try:
            total += len(replacement.encode("utf-8"))
        except UnicodeEncodeError:
            _raise_identity_limit()
        _ensure_bounded_size(total)


def _ensure_bounded_join(separator: str, values: Iterable[object], stringify: bool) -> list[str]:
    rendered: list[str] = []
    total = 0
    for index, value in enumerate(values):
        if index >= MAX_WORKFLOW_DEFINITION_GRAPH_VISITS:
            _raise_identity_limit()
        if not stringify and not isinstance(value, str):
            raise TypeError("sequence item is not a string")
        text = _bounded_text(value)
        total += len(text.encode("utf-8"))
        if index:
            total += len(separator.encode("utf-8"))
        _ensure_bounded_size(total)
        rendered.append(text)
    return rendered


def _bounded_center_filter(value: object, width: int = 80) -> str:
    text = _bounded_text(value)
    if isinstance(width, int):
        _ensure_bounded_padding(text, width)
    return do_center(text, width)


def _bounded_indent_filter(value: object, width: int | str = 4, first: bool = False, blank: bool = False) -> str:
    text = _bounded_text(value)
    if isinstance(width, str):
        indentation_size = len(width.encode("utf-8"))
    elif isinstance(width, int):
        indentation_size = max(width, 0)
    else:
        return do_indent(text, width, first, blank)
    line_count = len(text.splitlines()) + 1
    _ensure_bounded_size(
        len(text.encode("utf-8")) + line_count * indentation_size + line_count + (indentation_size if first else 0)
    )
    return do_indent(text, width, first, blank)


@pass_environment
def _bounded_wordwrap_filter(
    environment: Any,
    value: object,
    width: int = 79,
    break_long_words: bool = True,
    wrapstring: str | None = None,
    break_on_hyphens: bool = True,
) -> str:
    text = _bounded_text(value)
    separator = environment.newline_sequence if wrapstring is None else _bounded_text(wrapstring)
    paragraphs = [
        textwrap.wrap(
            line,
            width=width,
            expand_tabs=False,
            replace_whitespace=False,
            break_long_words=break_long_words,
            break_on_hyphens=break_on_hyphens,
        )
        for line in text.splitlines()
    ]
    rendered_size = sum(len(line.encode("utf-8")) for lines in paragraphs for line in lines)
    separator_count = sum(max(len(lines) - 1, 0) for lines in paragraphs) + max(len(paragraphs) - 1, 0)
    _ensure_bounded_size(rendered_size + separator_count * len(separator.encode("utf-8")))
    return separator.join(separator.join(lines) for lines in paragraphs)


@pass_eval_context
def _bounded_join_filter(
    eval_context: Any, value: Iterable[object], separator: object = "", attribute: Any = None
) -> str:
    separator_text = _bounded_text(separator)
    getter = make_attrgetter(eval_context.environment, attribute) if attribute is not None else None
    values = (getter(item) for item in value) if getter is not None else value
    return separator_text.join(_ensure_bounded_join(separator_text, values, stringify=True))


def _bounded_format_filter(value: object, *args: object, **kwargs: object) -> str:
    if args and kwargs:
        raise TypeError("can't handle positional and keyword arguments at the same time")
    source = _bounded_text(value)
    format_values: object = kwargs or args
    _ensure_bounded_percent_format(source, format_values)
    return source % format_values


class _BoundedIdentityTemplateEnvironment(WorkflowSandboxedEnvironment):
    intercepted_binops = frozenset({"+", "*", "**", "%"})

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        if operator == "+":
            if isinstance(left, str) and isinstance(right, str):
                size = len(left.encode("utf-8")) + len(right.encode("utf-8"))
            elif (
                isinstance(left, bytes)
                and isinstance(right, bytes)
                or isinstance(left, bytearray)
                and isinstance(right, bytearray)
                or isinstance(left, list)
                and isinstance(right, list)
                or isinstance(left, tuple)
                and isinstance(right, tuple)
            ):
                size = _capped_repr_size(left) + _capped_repr_size(right)
            elif isinstance(left, int) and isinstance(right, int):
                if max(abs(left).bit_length(), abs(right).bit_length()) + 1 > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES * 8:
                    _raise_identity_limit()
                return super().call_binop(context, operator, left, right)
            else:
                return super().call_binop(context, operator, left, right)
            _ensure_bounded_size(size)
            return super().call_binop(context, operator, left, right)
        if operator == "**":
            if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
                _raise_identity_limit()
            if (
                isinstance(left, int)
                and isinstance(right, int)
                and right > 0
                and abs(left) > 1
                and abs(left).bit_length() * right > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES * 8
            ):
                _raise_identity_limit()
            return super().call_binop(context, operator, left, right)
        if operator == "%":
            if isinstance(left, str):
                _ensure_bounded_percent_format(left, right)
            elif not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
                _raise_identity_limit()
            return super().call_binop(context, operator, left, right)
        if isinstance(left, (str, bytes, bytearray, list, tuple)) and isinstance(right, int):
            sequence, repetitions = left, right
        elif isinstance(right, (str, bytes, bytearray, list, tuple)) and isinstance(left, int):
            sequence, repetitions = right, left
        elif isinstance(left, int) and isinstance(right, int):
            if (
                left
                and right
                and abs(left).bit_length() + abs(right).bit_length() > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES * 8
            ):
                _raise_identity_limit()
            return super().call_binop(context, operator, left, right)
        else:
            return super().call_binop(context, operator, left, right)
        if repetitions <= 0 or not sequence:
            return super().call_binop(context, operator, left, right)
        if isinstance(sequence, str):
            size = len(sequence.encode("utf-8"))
        elif isinstance(sequence, (bytes, bytearray)):
            size = len(sequence)
        else:
            size = _capped_repr_size(sequence)
        _ensure_bounded_size(size * max(repetitions, 0))
        return super().call_binop(context, operator, left, right)

    def call(self, context: Context, obj: Any, *args: Any, **kwargs: Any) -> Any:
        owner = getattr(obj, "__self__", None)
        method_name = getattr(obj, "__name__", None)
        wrapped = getattr(obj, "__wrapped__", None)
        format_owner = getattr(wrapped, "__self__", None)
        format_method = getattr(wrapped, "__name__", None)
        if isinstance(format_owner, str) and format_method in {"format", "format_map"}:
            if format_method == "format_map" and len(args) == 1 and isinstance(args[0], Mapping) and not kwargs:
                _ensure_bounded_brace_format(format_owner, (), args[0])
            elif format_method == "format":
                _ensure_bounded_brace_format(format_owner, args, kwargs)
        if (
            isinstance(owner, str)
            and method_name == "replace"
            and len(args) in {2, 3}
            and isinstance(args[0], str)
            and isinstance(args[1], str)
        ):
            count = args[2] if len(args) == 3 else kwargs.get("count")
            if count is None or isinstance(count, int):
                _ensure_bounded_replace(owner, args[0], args[1], count)
        elif isinstance(owner, str) and method_name in {"center", "ljust", "rjust"} and args:
            fill = args[1] if len(args) > 1 else " "
            if isinstance(args[0], int) and isinstance(fill, str):
                _ensure_bounded_padding(owner, args[0], fill)
        elif isinstance(owner, str) and method_name == "zfill" and args and isinstance(args[0], int):
            _ensure_bounded_padding(owner, args[0])
        elif isinstance(owner, str) and method_name == "expandtabs":
            tabsize = args[0] if args else 8
            if isinstance(tabsize, int):
                size = len(owner.encode("utf-8")) + owner.count("\t") * max(tabsize - 1, 0)
                _ensure_bounded_size(size)
        elif isinstance(owner, str) and method_name == "translate" and len(args) == 1:
            _ensure_bounded_translate(owner, args[0])
        elif isinstance(owner, str) and method_name == "join" and len(args) == 1:
            return owner.join(_ensure_bounded_join(owner, args[0], stringify=False))
        return super().call(context, obj, *args, **kwargs)


_IDENTITY_TEMPLATE_ENV = _BoundedIdentityTemplateEnvironment(finalize=_bounded_identity_value)
_IDENTITY_TEMPLATE_ENV.filters["replace"] = _bounded_replace_filter
_IDENTITY_TEMPLATE_ENV.filters["center"] = _bounded_center_filter
_IDENTITY_TEMPLATE_ENV.filters["indent"] = _bounded_indent_filter
_IDENTITY_TEMPLATE_ENV.filters["wordwrap"] = _bounded_wordwrap_filter
_IDENTITY_TEMPLATE_ENV.filters["join"] = _bounded_join_filter
_IDENTITY_TEMPLATE_ENV.filters["format"] = _bounded_format_filter


def _encoded_template_size(source: str) -> int:
    if len(source) > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
        return len(source)
    return len(source.encode("utf-8"))


def _lookup_key(node: nodes.Node) -> str | int | object:
    if isinstance(node, nodes.Const):
        value = node.value
        return value if isinstance(value, (str, int)) and not isinstance(value, bool) else _MISSING
    if (
        isinstance(node, nodes.Neg)
        and isinstance(node.node, nodes.Const)
        and isinstance(node.node.value, int)
        and not isinstance(node.node.value, bool)
    ):
        return -node.node.value
    return _MISSING


def _is_lookup(node: nodes.Node) -> bool:
    depth = 0
    while isinstance(node, (nodes.Getattr, nodes.Getitem)):
        depth += 1
        if depth > MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH:
            raise WorkflowDefinitionLimitError(
                f"Workflow identity templates support at most {MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH} lookup levels."
            )
        if isinstance(node, nodes.Getitem) and _lookup_key(node.arg) is _MISSING:
            return False
        node = node.node
    return isinstance(node, nodes.Name)


def parse_bounded_identity_template_source(source: str) -> nodes.Template:
    if _encoded_template_size(source) > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
        raise WorkflowDefinitionLimitError(
            f"Workflow identity templates support at most {MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES} bytes."
        )
    try:
        parsed = _IDENTITY_TEMPLATE_ENV.parse(source)
    except TemplateSyntaxError as exc:
        raise WorkflowDefinitionLimitError(
            "Workflow identity template must be a valid workflow identity template."
        ) from exc
    except RecursionError as exc:
        raise WorkflowDefinitionLimitError("Workflow identity template nesting is too deep.") from exc
    return parsed


def validate_identity_template_source(source: str) -> nodes.Template:
    parsed = parse_bounded_identity_template_source(source)
    if any(
        not isinstance(statement, nodes.Output)
        or any(not isinstance(value, nodes.TemplateData) and not _is_lookup(value) for value in statement.nodes)
        for statement in parsed.body
    ):
        raise WorkflowDefinitionLimitError(
            "Workflow identity templates support only literal text and name, item, and attribute lookups."
        )
    return parsed


def validate_renderable_identity_template_source(source: str) -> nodes.Template:
    parsed = parse_bounded_identity_template_source(source)
    stack = [parsed]
    while stack:
        node = stack.pop()
        if isinstance(node, (nodes.Getattr, nodes.Getitem)):
            depth = 0
            lookup = node
            while isinstance(lookup, (nodes.Getattr, nodes.Getitem)):
                depth += 1
                if depth > MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH:
                    raise WorkflowDefinitionLimitError(
                        f"Workflow identity templates support at most {MAX_WORKFLOW_IDENTITY_LOOKUP_DEPTH} lookup levels."
                    )
                lookup = lookup.node
        stack.extend(node.iter_child_nodes())
    return parsed


def render_bounded_identity_template(source: str, values: Mapping[str, Any]) -> str:
    validate_renderable_identity_template_source(source)
    pieces: list[str] = []
    rendered_bytes = 0
    try:
        for piece in _IDENTITY_TEMPLATE_ENV.from_string(source).generate(values):
            encoded = piece.encode("utf-8")
            rendered_bytes += len(encoded)
            if rendered_bytes > MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES:
                raise WorkflowDefinitionLimitError(
                    f"Rendered workflow identity supports at most {MAX_WORKFLOW_IDENTITY_TEMPLATE_BYTES} bytes."
                )
            pieces.append(piece)
    except WorkflowDefinitionLimitError:
        raise
    except RecursionError as exc:
        raise WorkflowDefinitionLimitError("Workflow identity template nesting is too deep.") from exc
    except UndefinedError as exc:
        raise WorkflowDefinitionLimitError("Workflow identity template lookup could not be resolved.") from exc
    except TemplateError as exc:
        raise WorkflowDefinitionLimitError("Workflow identity template could not be rendered.") from exc
    return "".join(pieces)
