from __future__ import annotations

import ast
import io
import re
import textwrap
import tokenize
import unicodedata
from dataclasses import dataclass, replace
from typing import Any, Collection, Iterator, Mapping
from urllib.parse import urlsplit

import structlog
import yaml

from skyvern.forge.sdk.workflow.code_block_security import INERT_SLOT_NAME
from skyvern.forge.sdk.workflow.reached_download_target import DOWNLOAD_CLAIM_HELPER_NAME
from skyvern.utils.templating import (
    blank_jinja_control_blocks,
    mask_jinja_control_blocks,
    strip_jinja_comments,
    strip_jinja_control_blocks,
)
from skyvern.utils.yaml_loader import dump_escaped_yaml, dump_workflow_yaml, safe_load_no_dates

LOG = structlog.get_logger()

CREDENTIAL_FILL_TOOL_NAME = "fill_credential_field"
# Recorded actions a workflow silently loses if dropped; a recording emits a repair step for them instead.
# Dropped hovers are tolerated: they are usually incidental to a located click.
RECORDING_REQUIRED_ACTION_TYPES = {
    "click": "click",
    "drag": "drag",
    "set_dialog_policy": "input_text",
    "type_text": "input_text",
    CREDENTIAL_FILL_TOOL_NAME: "input_text",
    "select_option": "select_option",
    "upload_file": "upload_file",
}

ENTRY_TARGET_VAR = "_scout_entry_target"
ENTRY_REUSED_VAR = "_scout_entry_reused_current_page"
ENTRY_RESUME_AFTER_AUTH_VAR = "_scout_entry_resume_after_auth"
ENTRY_RESUME_TARGET_VAR = "_scout_entry_resume_target"
ENTRY_OPENER_VAR = "_scout_entry_opener"
MONTH_HELPER_VAR = "_scout_month_to_iso"
ISO_DATE_HELPER_VAR = "_scout_iso_date_to_year_month"
PERIOD_DATE_PATTERN_HELPER_VAR = "_scout_period_date_pattern"
# Base name for the download var bound by `async with page.expect_download() as <name>:`.
DOWNLOAD_VAR_BASE = "dl_info"
DOWNLOAD_FILENAME_VAR_BASE = "downloaded_file_name"
_DOWNLOAD_PATH_VAR_BASE = "_downloaded_file_path"
_DOWNLOAD_OUTPUT_VAR_BASE = "downloaded_files"

# Names the code-block executor reserves in its exec() namespace (block.py build_safe_vars
# plus the injected `page`). A parameter key colliding with one of these is shadowed by the
# builtin at bind time (block.py's late safe globals let a persisted parameter keep its value,
# but a new block must not rely on that), so the synthesized fill would stringify the builtin.
# "username"/"password"/"totp"/"totp_identifier" are reserved too: CodeBlock.execute also
# injects a bound credential's fields under those bare names, so a plain parameter named
# `password` would resolve to the credential's secret value instead of the user input.
RESERVED_PARAM_NAMES = frozenset(
    {
        "page",
        "username",
        "password",
        "totp",
        "totp_identifier",
        "otp",
        "solve_captcha",
        "search_web",
        "read_document_text",
        "read_run_file",
        "open_page",
        "clear_browser_data",
        "attach_authorized_file",
        "set_dialog_policy",
        DOWNLOAD_CLAIM_HELPER_NAME,
        "print",
        "len",
        "range",
        "str",
        "int",
        "float",
        "dict",
        "list",
        "tuple",
        "set",
        "bool",
        "isinstance",
        "enumerate",
        "any",
        "all",
        "max",
        "min",
        "sum",
        "round",
        "abs",
        "sorted",
        "sleep",
        "asyncio",
        "re",
        "json",
        "html",
        "Exception",
        ENTRY_TARGET_VAR,
        ENTRY_REUSED_VAR,
        ENTRY_RESUME_AFTER_AUTH_VAR,
        ENTRY_RESUME_TARGET_VAR,
        ENTRY_OPENER_VAR,
        MONTH_HELPER_VAR,
        ISO_DATE_HELPER_VAR,
        PERIOD_DATE_PATTERN_HELPER_VAR,
        DOWNLOAD_VAR_BASE,
        f"{DOWNLOAD_VAR_BASE}_file",
        DOWNLOAD_FILENAME_VAR_BASE,
        _DOWNLOAD_PATH_VAR_BASE,
        _DOWNLOAD_OUTPUT_VAR_BASE,
    }
)

# Method name -> step action_type for the editor's static step preview (values are ActionType members,
# kept as string literals so this module does not import skyvern.webeye, matching code_block_synthesis.py).
# Must stay consistent with the two surfaces that record actions at runtime, so preview matches timeline:
# the runtime recorder's raw-Playwright maps (code_block_recorder._PAGE_ACTION_MAP / _LOCATOR_ACTION_MAP)
# and the @action_wrap(ActionType.X) decorators on the SkyvernPage high-level API (skyvern_page.py, e.g.
# page.extract / page.complete). null_action is excluded as a no-op probe.
_METHOD_ACTION_TYPES: dict[str, str] = {
    # raw Playwright (mirrors code_block_recorder)
    "goto": "goto_url",
    "click": "click",
    "dblclick": "click",
    "check": "checkbox",
    "uncheck": "checkbox",
    "tap": "click",
    "fill": "input_text",
    "type": "input_text",
    "press": "keypress",
    "press_sequentially": "input_text",
    "select_option": "select_option",
    "set_input_files": "upload_file",
    "hover": "hover",
    "drag_to": "drag",
    "go_back": "go_back",
    "go_forward": "go_forward",
    "reload": "reload_page",
    "evaluate": "execute_js",
    "wait_for_timeout": "wait",
    # SkyvernPage @action_wrap high-level API (mirrors skyvern_page.py). `extract` is excluded:
    # code blocks run on a raw Playwright page and must not reach the LLM extraction path.
    "fill_autocomplete": "input_text",
    "upload_file": "upload_file",
    "complete": "complete",
    "terminate": "terminate",
    "verification_code": "verification_code",
    "solve_captcha": "solve_captcha",
    "download_file": "download_file",
    "wait": "wait",
    "reload_page": "reload_page",
    "scroll": "scroll",
    "keypress": "keypress",
    "move": "move",
    "drag": "drag",
    "left_mouse": "left_mouse",
}
# Non-state-changing DOM reads -> an extract step in the editor outline only; deliberately absent
# from the runtime recorder maps so a read never fires a run-timeline action. Predicates, count(),
# and all() are excluded so a control-flow check never fabricates an extraction step.
_READ_METHODS: dict[str, str] = {
    "text_content": "extract",
    "all_text_contents": "extract",
    "inner_text": "extract",
    "all_inner_texts": "extract",
    "inner_html": "extract",
    "get_attribute": "extract",
    "input_value": "extract",
    "content": "extract",
}
# Methods whose natural-language `prompt` is the first positional argument (it is keyword-only on the
# interaction methods, which the keyword scan below already covers).
_PROMPT_POSITIONAL_METHODS: frozenset[str] = frozenset({"complete", "solve_captcha", "verification_code"})
# Injected into the code block's namespace as a bare builtin rather than a page method
# (block.py build_safe_vars), so it is called as `await solve_captcha(page)` with no receiver.
_BARE_NAME_METHODS: frozenset[str] = frozenset({"solve_captcha"})
# Awaited calls that are sync/no-op helpers — never surfaced as their own step.
_IGNORED_METHODS: frozenset[str] = frozenset(
    {"wait_for_load_state", "wait_for_selector", "wait_for_url", "wait_for_function"}
)

_STRING_LITERAL = re.compile(r"""^\s*['"](.*)['"]\s*$""", re.DOTALL)
_NAME_KWARG = re.compile(r"""name\s*=\s*['"]([^'"]+)['"]""")
# The repair line code_block_synthesis emits for a recorded action it could not replay.
_RECORDING_REPAIR_MESSAGE = re.compile(r"Recorded (\w+) needs repair: ")
_JINJA_TAGS = ("{{", "{%", "{#")
_UNQUOTABLE_MARKERS = (*_JINJA_TAGS, INERT_SLOT_NAME)
# Cs: a lone surrogate cannot be UTF-8 encoded, so the request carrying it would fail.
_UNQUOTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


@dataclass
class CodeActionSpan:
    action_type: str
    line_start: int
    line_end: int
    method: str
    receiver: str  # source of the call receiver, e.g. "page" or "page.get_by_role('link', name='Login')"
    first_arg: str | None  # source of the first call arg, if any
    prompt: str | None  # natural-language `prompt` argument value, if a string literal
    loop_var: str | None  # name of the enclosing for-loop target, if the call is inside one
    store_name: str | None = None  # where a read's value is stored: assigned variable, appended list, or dict key
    element_name: str | None = None  # visible name from get_by_role(name=...)/get_by_label/get_by_text
    goto_name: str | None = None
    goto_literal: str | None = None  # the string constant goto_name is bound to, when bound exactly once
    goto_url_literal: str | None = None
    input_literal: str | None = None  # the string literal a text input types, when it is safe to quote
    input_target: str | None = None  # source of the selector or receiver input_literal is typed into


def parse_code(code: str) -> ast.Module | None:
    # Stripping keeps Python that shares a line with a tag; commenting is the fallback for tag bodies that are not Python.
    for mask in (strip_jinja_control_blocks, mask_jinja_control_blocks):
        try:
            return ast.parse(mask(code))
        # CPython's parser reports source nested too deeply as MemoryError, not RecursionError.
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
    return None


_TEMPLATE_VALUE = re.compile(r"\{\{.*?\}\}")


def parse_without_comments(code: str) -> tuple[str, ast.Module] | None:
    """The code with its Python and Jinja comments taken out and every line kept, and its tree."""
    code = strip_jinja_comments(code)
    masked = blank_jinja_control_blocks(code)
    # A template value can hold the quotes of the string around it, which is Python only once it is filled in.
    for python in (masked, _TEMPLATE_VALUE.sub(lambda value: " " * len(value[0]), masked)):
        lines = code.split("\n")
        try:
            # Inside brackets the tokenizer accepts any indentation.
            for token in tokenize.generate_tokens(io.StringIO(f"(\n{python}\n)").readline):
                if token.type == tokenize.COMMENT:
                    row, column = token.start[0] - 2, token.start[1]
                    lines[row] = lines[row][:column].rstrip()
        except (SyntaxError, ValueError, tokenize.TokenError):
            continue
        bare = "\n".join(lines)
        source = textwrap.dedent(bare)
        if tree := parse_code(source) or parse_code(_TEMPLATE_VALUE.sub("0", source)):
            return bare, tree
    return None


_OWN_SCOPE_NODES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def _string_text(node: ast.AST) -> str:
    """The text that a string, an f-string or a sum of strings in the code stands for, without its unknown parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return node.value if isinstance(node.value, str) else node.value.decode(errors="replace")
    if isinstance(node, ast.JoinedStr):
        return "".join(_string_text(part) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return _string_text(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _string_text(node.left) + _string_text(node.right)
    return ""


def code_strings(tree: ast.Module) -> Iterator[tuple[str, int, int]]:
    """Each string that the code makes and each whole number in it, with its first and last line."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.expr):
            continue
        number = node.value if isinstance(node, ast.Constant) and type(node.value) is int else None
        if text := _string_text(node) if number is None else str(number):
            yield text, node.lineno, node.end_lineno or node.lineno


def outputs_its_variables(tree: ast.Module) -> bool:
    nodes: list[ast.AST] = [tree]
    sets_a_variable = False
    while nodes:
        node = nodes.pop()
        if isinstance(node, ast.Return):
            return False
        sets_a_variable |= isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        if not isinstance(node, _OWN_SCOPE_NODES):
            nodes.extend(ast.iter_child_nodes(node))
    return sets_a_variable


def analyze_code_actions(code: str) -> list[CodeActionSpan]:
    """Find browser-action calls in `code` and map each to an action_type + exact line range."""
    if not code or not code.strip():
        return []
    tree = parse_code(code)
    if tree is None:
        return []

    parents: dict[ast.AST, ast.AST] = {}
    parent_fields: dict[ast.AST, str] = {}
    for parent in ast.walk(tree):
        for field, value in ast.iter_fields(parent):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    parents[child] = parent
                    parent_fields[child] = field
    bindings = _name_bindings(tree)
    store_names: dict[ast.AST, str | None] = {}
    loop_vars: dict[ast.AST, str | None] = {}

    spans: list[CodeActionSpan] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and (repair_tool := _recording_repair_tool(node)) is not None:
            spans.append(
                CodeActionSpan(
                    action_type=RECORDING_REQUIRED_ACTION_TYPES[repair_tool],
                    line_start=node.lineno,
                    line_end=node.end_lineno or node.lineno,
                    method="raise",
                    receiver="",
                    first_arg=repair_tool,
                    prompt=None,
                    loop_var=None,
                )
            )
            continue
        if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        receiver_node: ast.expr | None
        if isinstance(call.func, ast.Attribute):
            method = call.func.attr
            receiver_node = call.func.value
        elif isinstance(call.func, ast.Name) and call.func.id in _BARE_NAME_METHODS:
            method = call.func.id
            receiver_node = None
        else:
            continue
        if method in _IGNORED_METHODS:
            continue
        action_type = _METHOD_ACTION_TYPES.get(method) or _READ_METHODS.get(method)
        if action_type is None:
            continue
        goto_url = _goto_url_node(call, method)
        goto_arg = goto_url if isinstance(goto_url, ast.Name) else None
        first_arg = (call.args[0] if call.args else goto_url) if receiver_node is not None else None
        goto_literal = None
        if goto_arg is not None:
            goto_literal = _address_without_secrets(
                _same_body_string_binding(node, goto_arg, bindings, parents, parent_fields)
            )
        input_literal = input_target = None
        if action_type == "input_text":
            input_literal, input_target = _typed_value(node, call, receiver_node, bindings, parents, parent_fields)
        spans.append(
            CodeActionSpan(
                action_type=action_type,
                line_start=node.lineno,
                line_end=getattr(node, "end_lineno", None) or node.lineno,
                method=method,
                receiver=_safe_unparse(receiver_node) if receiver_node is not None else "",
                first_arg=_safe_unparse(first_arg) if first_arg is not None else None,
                prompt=_prompt_literal(call, method),
                loop_var=_enclosing_loop_var(node, parents, loop_vars),
                store_name=_store_name(node, parents, store_names) if action_type == "extract" else None,
                element_name=(
                    _element_name(receiver_node) if action_type == "extract" and receiver_node is not None else None
                ),
                goto_name=goto_arg.id if goto_arg else None,
                goto_literal=goto_literal,
                goto_url_literal=_constant_str(goto_url) if goto_url is not None else None,
                input_literal=input_literal,
                input_target=input_target,
            )
        )
    spans.sort(key=lambda s: (s.line_start, s.line_end))
    return spans


def _recording_repair_tool(node: ast.Raise) -> str | None:
    if not isinstance(node.exc, ast.Call) or not node.exc.args:
        return None
    match = _RECORDING_REPAIR_MESSAGE.match(_constant_str(node.exc.args[0]) or "")
    tool = match.group(1) if match else None
    return tool if tool in RECORDING_REQUIRED_ACTION_TYPES else None


def _prompt_literal(call: ast.Call, method: str) -> str | None:
    """The natural-language `prompt` argument as a string literal, else None.

    Decode the constant straight off the AST node — re-parsing ast.unparse output would
    re-escape real newlines/tabs in a block-scalar prompt into literal "\\n" the copy can't collapse.
    """
    for keyword in call.keywords:
        if keyword.arg == "prompt":
            return _constant_str(keyword.value)
    if method in _PROMPT_POSITIONAL_METHODS and call.args:
        return _constant_str(call.args[0])
    return None


def code_typed_values(code: str) -> list[tuple[int, str, str]]:
    """(line, target, value) for each text input whose value is a literal safe to quote as one line of prompt data."""
    source = textwrap.dedent(code)
    lines = source.splitlines()
    return [
        (span.line_start, span.input_target, span.input_literal)
        for span in analyze_code_actions(source)
        if span.input_literal is not None
        and span.input_target
        and not _breaks_a_quoted_line(span.input_target)
        # Parsing strips Jinja tags even inside string literals, so the literal must be checked on the raw lines too.
        and not any(tag in line for line in lines[span.line_start - 1 : span.line_end] for tag in _JINJA_TAGS)
    ]


def _typed_value(
    awaited: ast.Await,
    call: ast.Call,
    receiver: ast.expr | None,
    bindings: dict[str, list[ast.AST]],
    parents: dict[ast.AST, ast.AST],
    parent_fields: dict[ast.AST, str],
) -> tuple[str | None, str | None]:
    keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg}
    value_node = keywords.get("value") or keywords.get("text")
    selector_node = keywords.get("selector")
    if value_node is None and len(call.args) >= 2:
        selector_node, value_node = call.args[0], call.args[1]
    elif value_node is None and len(call.args) == 1 and _is_locator(receiver, bindings, parents):
        value_node = call.args[0]
    elif value_node is not None and selector_node is None and call.args:
        selector_node = call.args[0]
    if value_node is None:
        return None, None
    if isinstance(value_node, ast.Name):
        value = _same_body_string_binding(awaited, value_node, bindings, parents, parent_fields)
    else:
        value = _constant_str(value_node)
    target: str | None
    if selector_node is not None:
        target = _constant_str(selector_node) or _safe_unparse(selector_node)
    else:
        target = _safe_unparse(receiver) if receiver is not None else None
    return _quotable(value), target


def _quotable(value: str | None) -> str | None:
    """The literal unchanged when it cannot break out of one quoted line of data, else None."""
    return None if value is None or _breaks_a_quoted_line(value) else value


def _breaks_a_quoted_line(text: str) -> bool:
    # json.dumps escapes characters below U+0020, so only the ones it leaves raw can break the rendered row.
    return any(m in text for m in _UNQUOTABLE_MARKERS) or any(
        ch >= " " and unicodedata.category(ch) in _UNQUOTABLE_CATEGORIES for ch in text
    )


def _is_locator(receiver: ast.expr | None, bindings: dict[str, list[ast.AST]], parents: dict[ast.AST, ast.AST]) -> bool:
    """A call result, a name bound once to one, or `.first`/`.last` of either: a Locator, whose lone fill arg is its value."""
    # ponytail: any Call-shaped receiver counts, so `page.frame(...).fill('#sel')` reads its selector as a value; resolve
    # receiver types if that shape shows up.
    receiver = _without_first_last(receiver)
    if isinstance(receiver, ast.Call):
        return True
    if not isinstance(receiver, ast.Name) or len(bindings.get(receiver.id, [])) != 1:
        return False
    assign = parents.get(bindings[receiver.id][0])
    return (
        isinstance(assign, ast.Assign)
        and len(assign.targets) == 1
        and isinstance(_without_first_last(assign.value), ast.Call)
    )


def _without_first_last(node: ast.expr | None) -> ast.expr | None:
    while isinstance(node, ast.Attribute) and node.attr in ("first", "last"):
        node = node.value
    return node


def _goto_url_node(call: ast.Call, method: str) -> ast.expr | None:
    if method != "goto":
        return None
    if call.args:
        return call.args[0]
    return next((keyword.value for keyword in call.keywords if keyword.arg == "url"), None)


_PASS_UP = object()


def _store_name(node: ast.AST, parents: dict[ast.AST, ast.AST], cache: dict[ast.AST, str | None]) -> str | None:
    """Where the enclosing statement stores a read's value, or None for any use that could borrow an unrelated name.

    Memoized per node, so reads sharing one long expression (a chain of `+`) walk it once in total."""
    visited: list[ast.AST] = []
    current = node
    while current not in cache:
        visited.append(current)
        outcome = _stored_in(parents.get(current), current)
        if outcome is _PASS_UP:
            current = parents[current]
            continue
        cache[current] = outcome if isinstance(outcome, str) else None
    result = cache[current]
    for seen in visited:
        cache[seen] = result
    return result


def _stored_in(parent: ast.AST | None, current: ast.AST) -> object:
    """The name `parent` stores `current` in, None when there is none, or _PASS_UP to keep walking up."""
    if parent is None:
        return None
    if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        if parent.value is current and len(targets) == 1 and isinstance(targets[0], ast.Name):
            return targets[0].id
        return None
    if isinstance(parent, ast.Dict):
        key = next((key for key, value in zip(parent.keys, parent.values) if value is current), None)
        return _constant_str(key) if key is not None else None
    if isinstance(parent, ast.Call):
        if parent.func is current:
            return _PASS_UP
        func = parent.func
        if (
            current in parent.args
            and isinstance(func, ast.Attribute)
            and func.attr == "append"
            and isinstance(func.value, ast.Name)
        ):
            return func.value.id
        return None
    if isinstance(parent, (ast.Attribute, ast.Subscript)) and parent.value is current:
        return _PASS_UP
    if isinstance(parent, (ast.BinOp, ast.BoolOp, ast.UnaryOp)):
        return _PASS_UP
    return None


def _element_name(receiver: ast.AST) -> str | None:
    """The nearest visible element name cited by a get_by_role/get_by_label/get_by_text call in the receiver chain."""
    node: ast.AST | None = receiver
    while node is not None:
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("get_by_role", "get_by_label", "get_by_text"):
                for keyword in node.keywords:
                    if keyword.arg == "name" or (keyword.arg == "text" and func.attr != "get_by_role"):
                        return _constant_str(keyword.value)
                if func.attr != "get_by_role" and node.args:
                    return _constant_str(node.args[0])
                return None
            node = func
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            node = node.value
        else:
            node = None
    return None


def _name_bindings(tree: ast.AST) -> dict[str, list[ast.AST]]:
    bindings: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.alias):
            names = [node.asname or node.name.split(".")[0]]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names = list(node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            names = [node.name]
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names = [node.rest]
        else:
            continue
        for name in names:
            bindings.setdefault(name, []).append(node)
    return bindings


def _same_body_string_binding(
    awaited: ast.AST,
    name: ast.Name,
    bindings: dict[str, list[ast.AST]],
    parents: dict[ast.AST, ast.AST],
    parent_fields: dict[ast.AST, str],
) -> str | None:
    """The string `name` holds, when its only binding is `name = "<str>"` earlier in the call's own statement body."""
    if len(bindings.get(name.id, [])) != 1:
        return None
    assignment = parents.get(bindings[name.id][0])
    if not isinstance(assignment, ast.Assign) or len(assignment.targets) != 1:
        return None
    statement = awaited
    while not isinstance(statement, ast.stmt):
        statement = parents[statement]
    if (
        parents.get(assignment) is not parents.get(statement)
        or parent_fields.get(assignment) != parent_fields.get(statement)
        or assignment.lineno >= statement.lineno
    ):
        return None
    return _constant_str(assignment.value)


def _address_without_secrets(value: str | None) -> str | None:
    """The literal unchanged when it is a plain http(s) address, else None so the label names the variable instead.

    Credentials, a query, a fragment, or a template placeholder never reach a label."""
    if not value or "{{" in value:
        return None
    try:
        parts = urlsplit(value)
        plain = (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and "@" not in parts.netloc
            and not parts.query
            and not parts.fragment
            and (parts.port is None or parts.port > 0)
        )
    except ValueError:
        return None
    return value if plain else None


def _constant_str(node: ast.AST) -> str | None:
    """The decoded value of a string-literal AST node, else None (e.g. a variable or f-string)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _enclosing_loop_var(node: ast.AST, parents: dict[ast.AST, ast.AST], cache: dict[ast.AST, str | None]) -> str | None:
    """Name of the nearest enclosing for-loop's target, when it is a plain variable (memoized per ancestor)."""
    visited: list[ast.AST] = []
    current = parents.get(node)
    result: str | None = None
    while current is not None:
        if current in cache:
            result = cache[current]
            break
        visited.append(current)
        if isinstance(current, (ast.For, ast.AsyncFor)) and isinstance(current.target, ast.Name):
            result = current.target.id
            break
        current = parents.get(current)
    for seen in visited:
        cache[seen] = result
    return result


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _string_value(arg: str | None) -> str | None:
    """Return the inner text of a simple string-literal call argument, else None."""
    if not arg:
        return None
    m = _STRING_LITERAL.match(arg)
    return m.group(1) if m else None


def _target_label(receiver: str, first_arg: str | None) -> str:
    """A short human label for the element a call acts on."""
    # Prefer an accessible name from get_by_role/get_by_label/get_by_text(name=... or "literal").
    name_kwarg = _NAME_KWARG.search(receiver)
    if name_kwarg:
        return f'"{name_kwarg.group(1)}"'
    for getter in ("get_by_label", "get_by_text", "get_by_placeholder"):
        idx = receiver.find(f"{getter}(")
        if idx != -1:
            inner = receiver[idx + len(getter) + 1 :]
            lit = _string_value(inner.split(",", 1)[0].rstrip(")"))
            if lit:
                return f'"{lit}"'
    return "the element"


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _humanize_identifier(name: str) -> str:
    return name.replace("_", " ").strip()


def _describe(span: CodeActionSpan) -> str:
    # A natural-language `prompt` is the author's own reader-facing intent (e.g.
    # "Extract the URLs of the top 20 posts"); prefer it over a structural label, but
    # ignore a whitespace-only prompt so a step never renders with blank copy.
    if span.prompt:
        normalized = _normalize_whitespace(span.prompt)
        if normalized:
            return normalized
    if span.method == "raise":
        return f"Repair recorded {span.first_arg}"
    value = _string_value(span.first_arg)
    if span.action_type == "goto_url":
        if value:
            return f"Open {value}"
        # A non-literal URL is a link discovered at runtime; say what/why instead of
        # a repeated generic "Open the page". Inside a loop it opens each iterated item.
        if span.loop_var:
            return f"Open each {_humanize_identifier(span.loop_var)}"
        if span.goto_literal:
            return f"Open {span.goto_literal}"
        if span.goto_name:
            return f"Open the {_humanize_identifier(span.goto_name)}"
        return "Open the linked page"
    if span.action_type == "extract":
        store = _humanize_identifier(span.store_name) if span.store_name else None
        if store and span.element_name:
            return f'Extract {store} from "{span.element_name}"'
        if store:
            return f"Extract {store}"
        if span.element_name:
            return f'Extract "{span.element_name}"'
        return "Extract information from the page"
    if span.action_type == "click":
        return f"Click {_target_label(span.receiver, span.first_arg)}"
    if span.action_type == "checkbox":
        return f"Toggle {_target_label(span.receiver, span.first_arg)}"
    if span.action_type == "hover":
        return f"Hover over {_target_label(span.receiver, span.first_arg)}"
    if span.action_type == "input_text":
        return f"Type into {_target_label(span.receiver, span.first_arg)}"
    if span.action_type == "select_option":
        target = _target_label(span.receiver, span.first_arg)
        return f"Select {value} in {target}" if value else f"Select an option in {target}"
    if span.action_type == "keypress":
        return f"Press {value}" if value else "Press a key"
    if span.action_type == "upload_file":
        return f"Upload a file to {_target_label(span.receiver, span.first_arg)}"
    if span.action_type == "wait":
        return "Wait"
    if span.action_type == "go_back":
        return "Go back"
    if span.action_type == "go_forward":
        return "Go forward"
    if span.action_type == "reload_page":
        return "Reload the page"
    if span.action_type == "execute_js":
        return "Run a script"
    if span.action_type == "complete":
        return "Confirm the page is complete"
    if span.action_type == "terminate":
        return "Stop the workflow"
    if span.action_type == "solve_captcha":
        return "Solve the captcha"
    if span.action_type == "verification_code":
        return "Enter the verification code"
    if span.action_type == "download_file":
        return "Download a file"
    if span.action_type == "scroll":
        return "Scroll the page"
    if span.action_type in ("move", "drag", "left_mouse"):
        return "Move the cursor"
    return "Run a step"


def _consolidate_read_spans(spans: list[CodeActionSpan]) -> list[CodeActionSpan]:
    """Merge adjacent raw DOM reads that carry the same label into one extract span."""
    consolidated: list[CodeActionSpan] = []
    for span in spans:
        prev = consolidated[-1] if consolidated else None
        if (
            span.method in _READ_METHODS
            and prev is not None
            and prev.method in _READ_METHODS
            and _describe(prev) == _describe(span)
        ):
            consolidated[-1] = replace(prev, line_end=max(prev.line_end, span.line_end))
            continue
        consolidated.append(span)
    return consolidated


def derive_code_block_steps(code: str) -> list[dict[str, Any]]:
    """Derive the ordered plain-language steps for a code block from its code (deterministic)."""
    return [
        {
            "description": _describe(span),
            "action_type": span.action_type,
            "line_start": span.line_start,
            "line_end": span.line_end,
        }
        for span in _consolidate_read_spans(analyze_code_actions(code))
    ]


def is_code_block_type(block_type: object) -> bool:
    """True for every spelling the schema later canonicalizes to ``code``, so a pre-normalization
    pass cannot be skipped by an alias."""
    return isinstance(block_type, str) and block_type.strip().lower() == "code"


def _iter_code_block_dicts(node: Any) -> Iterator[dict[str, Any]]:
    """Yield every code-block dict anywhere in the workflow structure (handles nested loop_blocks)."""
    if isinstance(node, dict):
        if is_code_block_type(node.get("block_type")) and isinstance(node.get("code"), str):
            yield node
        for value in node.values():
            yield from _iter_code_block_dicts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_code_block_dicts(item)


def derive_code_block_steps_in_yaml(workflow_yaml: str) -> str:
    """Return workflow_yaml with each code block's `steps` rebuilt from its `code`, discarding any it carried."""
    try:
        data = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return workflow_yaml
    if not isinstance(data, (dict, list)):
        return workflow_yaml

    changed = False
    for block in _iter_code_block_dicts(data):
        derived = derive_code_block_steps(block["code"])
        if block.get("steps") != derived:
            block["steps"] = derived
            changed = True

    if not changed:
        return workflow_yaml
    return dump_escaped_yaml(data)


def fill_code_block_error_code_mappings_in_yaml(workflow_yaml: str, *, prior_yaml: str | None = None) -> str:
    """Preserve omitted code-block manifests by label while honoring explicit removal.

    An absent key means regeneration omitted the manifest. ``null`` and ``{}``
    are deliberate values and therefore remain untouched.
    """
    try:
        data = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return workflow_yaml
    if not isinstance(data, (dict, list)) or not prior_yaml:
        return workflow_yaml

    try:
        prior_data = safe_load_no_dates(prior_yaml)
    except yaml.YAMLError:
        return workflow_yaml
    if not isinstance(prior_data, (dict, list)):
        return workflow_yaml

    prior_mappings: dict[str, Any] = {}
    for block in _iter_code_block_dicts(prior_data):
        label = block.get("label")
        if isinstance(label, str) and "error_code_mapping" in block:
            prior_mappings[label] = block["error_code_mapping"]

    changed = False
    for block in _iter_code_block_dicts(data):
        label = block.get("label")
        if "error_code_mapping" not in block and isinstance(label, str) and label in prior_mappings:
            block["error_code_mapping"] = prior_mappings[label]
            changed = True

    if not changed:
        return workflow_yaml
    return dump_escaped_yaml(data)


def _declared_parameter_keys(data: Any) -> set[str]:
    definition = data.get("workflow_definition") if isinstance(data, dict) else None
    parameters = definition.get("parameters") if isinstance(definition, dict) else None
    if not isinstance(parameters, list):
        return set()
    return {
        key
        for parameter in parameters
        if isinstance(parameter, dict)
        for key in [str(parameter.get("key") or "").strip()]
        if key
    }


def _referenced_names(code: str) -> set[str]:
    """Identifiers the code actually reads.

    Read from the syntax rather than the text: a parameter named in a docstring or a string
    literal is not a reference, and binding on one would put a credential in the scope of a
    block that never asked for it. Unparseable code names nothing rather than everything.
    """
    try:
        tree = ast.parse(textwrap.dedent(code or "").strip())
    except SyntaxError:
        return set()
    # Load context only: a block that assigns the name defines its own, and binding the real
    # value there would widen a credential's scope to code that never read the parameter.
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}


def bind_referenced_parameters_in_yaml(workflow_yaml: str) -> str:
    """Return workflow_yaml with each code block's ``parameter_keys`` covering the declared
    parameters its own code names.

    A block's runtime scope is built from ``parameter_keys``; a name the code uses but the
    block never lists is absent at runtime, and the block dies on ``NameError`` after the
    browser work is already done. The reference in the code is the intent, so bind from it
    rather than require the submission to repeat itself. Only keys the workflow already
    declares can be added, so this cannot invent a binding.
    """
    try:
        data = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return workflow_yaml
    if not isinstance(data, (dict, list)):
        return workflow_yaml

    declared = _declared_parameter_keys(data)
    if not declared:
        return workflow_yaml

    changed = False
    for block in _iter_code_block_dicts(data):
        code = block["code"]
        # A key colliding with an executor-reserved name is dropped at bind time, and the
        # credential-field names resolve to a bound credential's secret instead of the
        # parameter, so binding one would hand the block the wrong value entirely.
        referenced = (declared & _referenced_names(code)) - RESERVED_PARAM_NAMES
        raw_keys = block.get("parameter_keys")
        existing = [key for key in raw_keys if isinstance(key, str)] if isinstance(raw_keys, list) else []
        missing = [key for key in sorted(referenced) if key not in existing]
        if not missing:
            continue
        block["parameter_keys"] = existing + missing
        changed = True

    if not changed:
        return workflow_yaml
    return dump_escaped_yaml(data)


def _user_owned_goal_labels(workflow_yaml: str, *, awaiting_rebuild: bool) -> list[str]:
    try:
        data = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return []
    if not isinstance(data, (dict, list)):
        return []
    labels: list[str] = []
    for block in _iter_code_block_dicts(data):
        label = block.get("label")
        if not isinstance(label, str) or not label or block.get("user_owned_goal") is not True:
            continue
        if awaiting_rebuild and block.get("goal_needs_regeneration") is not True:
            continue
        labels.append(label)
    return labels


_USER_OWNED_GOAL_FIELDS = ("user_owned_goal", "goal_needs_regeneration")
_CODE_EDITED_BY_HAND_FIELD = "code_edited_by_hand"


def code_block_labels_with_user_owned_goal(workflow_yaml: str) -> list[str]:
    return _user_owned_goal_labels(workflow_yaml, awaiting_rebuild=False)


def code_block_labels_awaiting_goal_rebuild(workflow_yaml: str) -> list[str]:
    return _user_owned_goal_labels(workflow_yaml, awaiting_rebuild=True)


@dataclass(frozen=True)
class UserOwnedGoalCarry:
    """The candidate workflow with user-owned Goals restored, and what the carry kept or dropped."""

    workflow_yaml: str
    kept: list[str]
    dropped: list[str]

    @property
    def kept_message(self) -> str | None:
        if not self.kept:
            return None
        return (
            "The user wrote these blocks' Goals, so the stored Goal text was kept and the submitted "
            "prompt was discarded for them."
        )

    @property
    def dropped_message(self) -> str | None:
        if not self.dropped:
            return None
        return (
            "These blocks carried a Goal the user wrote and are absent from the accepted workflow, so "
            "their Goal is gone: " + ", ".join(self.dropped) + "."
        )


def fill_missing_code_block_goals_in_yaml(workflow_yaml: str, declared_goals: Mapping[str, str]) -> str:
    """Sets a code block's missing or blank prompt to its declared goal; a present prompt is never replaced."""
    if not declared_goals:
        return workflow_yaml
    try:
        data = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return workflow_yaml
    if not isinstance(data, dict):
        return workflow_yaml
    changed = False
    for block in _iter_code_block_dicts(data):
        label = block.get("label")
        goal = declared_goals.get(label) if isinstance(label, str) else None
        prompt = block.get("prompt")
        if goal and (prompt is None or (isinstance(prompt, str) and not prompt.strip())):
            block["prompt"] = goal
            changed = True
    return dump_workflow_yaml(data) if changed else workflow_yaml


def carry_user_owned_goals_in_yaml(
    workflow_yaml: str,
    *,
    prior_yaml: str | None = None,
    rebuilt_labels: Collection[str] = (),
    goal_rewritten_labels: Collection[str] = (),
) -> UserOwnedGoalCarry:
    """Ownership and code_edited_by_hand are read from prior_yaml alone, so a submission can neither mint
    nor drop them. goal_needs_regeneration clears for labels in rebuilt_labels. code_edited_by_hand clears only
    when the stored Goal now describes the code: a declared and changed Goal on a block the person does not own,
    or the rebuild of a pending person-owned Goal."""
    try:
        data = safe_load_no_dates(workflow_yaml)
        prior_data = safe_load_no_dates(prior_yaml) if prior_yaml else {}
    except yaml.YAMLError:
        return UserOwnedGoalCarry(workflow_yaml, [], [])
    if not isinstance(prior_data, dict) or not isinstance(data, dict):
        return UserOwnedGoalCarry(workflow_yaml, [], [])

    owned_prior_blocks: dict[str, dict[str, Any]] = {}
    hand_edited_prior_prompts: dict[str, Any] = {}
    for prior_block in _iter_code_block_dicts(prior_data):
        prior_label = prior_block.get("label")
        if not isinstance(prior_label, str):
            continue
        if prior_block.get("user_owned_goal") is True:
            owned_prior_blocks[prior_label] = prior_block
        if prior_block.get(_CODE_EDITED_BY_HAND_FIELD) is True:
            hand_edited_prior_prompts[prior_label] = prior_block.get("prompt")

    rebuilt = set(rebuilt_labels)
    goal_rewritten = set(goal_rewritten_labels)
    changed = False
    kept: list[str] = []
    submitted_labels: set[str] = set()
    for block in _iter_code_block_dicts(data):
        label = block.get("label")
        if isinstance(label, str):
            submitted_labels.add(label)
        owner = owned_prior_blocks.get(label) if isinstance(label, str) else None
        if isinstance(label, str) and label in hand_edited_prior_prompts:
            goal_matches_code = (
                label in rebuilt and owner.get("goal_needs_regeneration") is True
                if owner is not None
                else label in goal_rewritten and block.get("prompt") != hand_edited_prior_prompts[label]
            )
        else:
            goal_matches_code = True
        if not goal_matches_code:
            if block.get(_CODE_EDITED_BY_HAND_FIELD) is not True:
                block[_CODE_EDITED_BY_HAND_FIELD] = True
                changed = True
        elif block.get(_CODE_EDITED_BY_HAND_FIELD):
            del block[_CODE_EDITED_BY_HAND_FIELD]
            changed = True
        if owner is None or not isinstance(label, str):
            for field in _USER_OWNED_GOAL_FIELDS:
                if block.get(field):
                    del block[field]
                    changed = True
            continue
        owned_prompt = owner.get("prompt")
        restored: dict[str, Any] = {
            "user_owned_goal": True,
            "goal_needs_regeneration": owner.get("goal_needs_regeneration") is True and label not in rebuilt,
        }
        if isinstance(owned_prompt, str):
            restored["prompt"] = owned_prompt
            if block.get("prompt") != owned_prompt:
                kept.append(label)
        for field, value in restored.items():
            if block.get(field) != value:
                block[field] = value
                changed = True

    dropped = sorted(
        label
        for label, owned_block in owned_prior_blocks.items()
        if label not in submitted_labels and isinstance(owned_block.get("prompt"), str)
    )
    if dropped:
        LOG.info("submission omitted user-owned goal blocks", dropped_labels=dropped)

    carried_yaml = dump_workflow_yaml(data) if changed else workflow_yaml
    return UserOwnedGoalCarry(carried_yaml, sorted(kept), dropped)


def user_owned_goal_carry_disclosure(carry: UserOwnedGoalCarry) -> dict[str, str | list[str]]:
    """What the model must be told about Goals it submitted that the carry overrode or lost."""
    disclosure: dict[str, str | list[str]] = {}
    if carry.kept_message is not None:
        disclosure["stored_goal_kept"] = carry.kept
        disclosure["stored_goal_kept_message"] = carry.kept_message
    if carry.dropped_message is not None:
        disclosure["stored_goal_dropped"] = carry.dropped
        disclosure["stored_goal_dropped_message"] = carry.dropped_message
    return disclosure
