"""Which characters of a rendered block template came from a web page rather than the workflow author.

The primary render is never touched. A second render of the same raw template, with an immutable twin of the
same environment and the same ``template_data``, wraps every output expression that reads a page-derived name in
sentinels drawn fresh for that render, so no page value can contain them; it is accepted only when stripping the
sentinels gives back the primary string byte for byte, and otherwise the field falls back to whole-field treatment
(``unmarked``).
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from jinja2 import nodes
from jinja2.runtime import Undefined
from jinja2.sandbox import SandboxedEnvironment

from skyvern.forge.sdk.workflow.models.parameter import ContextParameter, OutputParameter, WorkflowParameter
from skyvern.utils.templating import (
    ImmutableWorkflowSandboxedEnvironment,
    WorkflowSandboxedEnvironment,
    get_jinja_template_variable_roots,
)

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext

# Prefixes of the per-render sentinels; each render appends its own random token.
OPEN = "\ue010"
CLOSE = "\ue011"
# On both sides of a page's number, truth value, or empty text, which can't instruct a model.
BARE = "\ue012"
# Injected into the marked render's context only; the context key wins over any same-named template value.
_MARK = "skyvern_page_derived_mark"
_MARK_DATA = "skyvern_page_derived_data_mark"
# Jinja's own line breaks, which set a template node's line number.
JINJA_NEWLINE_RE = re.compile(r"\r\n|\r|\n")

RUN_META_ROOTS = frozenset(
    "workflow_title workflow_id workflow_permanent_id workflow_run_id current_date browser_session_id current_index".split()
)
RUN_OUTPUT_ROOTS = frozenset({"workflow_run_outputs", "workflow_run_summary"})
LOOP_VALUE_ROOTS = frozenset({"current_value", "current_item"})
_UNSUPPORTED_NODES = (
    nodes.Macro,
    nodes.CallBlock,
    nodes.Include,
    nodes.Import,
    nodes.FromImport,
    nodes.Extends,
    nodes.Block,
    nodes.FilterBlock,
    nodes.ScopedEvalContextModifier,
)
# Without taint propagation a name bound from a page value would render unmarked, so the field is shown as unmarked, and
# only the template's own words count as the owner's.
_BINDING_NODES = (nodes.Assign, nodes.AssignBlock, nodes.For, nodes.With)

_IMMUTABLE_TWINS: dict[SandboxedEnvironment, ImmutableWorkflowSandboxedEnvironment] = {}

RootClass = Literal[
    "output_key",
    "block_label",
    "loop_value",
    "run_outputs",
    "unknown",
    "parent_run_parameter",
    "event_parameter",
    "script_parameter_payload",
]
# Roots whose origin is not known to be page or customer: the field gets the unverified-origin qualifier.
UNVERIFIED_ROOT_CLASSES: frozenset[RootClass] = frozenset({"unknown", "parent_run_parameter", "event_parameter"})
Status = Literal["none", "marked", "sole", "unmarked"]
# Called after a successful primary render with (env, template_data, primary).
PageDerivedCapture = Callable[[SandboxedEnvironment, dict[str, Any], str], None]


@dataclass(frozen=True)
class PageDerivedRender:
    status: Status
    # ``(is_page, text)`` runs of a checked marked render, whose texts join to the primary string.
    segments: tuple[tuple[bool, str], ...] | None = None
    reason: str | None = None
    root_classes: dict[str, RootClass] = field(default_factory=dict)
    # The same runs, where a page's number, truth value, or empty text is the page's too: the owner didn't write it. Also
    # set for a template that gives a page's value another name.
    strict_segments: tuple[tuple[bool, str], ...] | None = None


def owner_render(text: str) -> PageDerivedRender:
    """The record of a ``text`` that reads no page and no event."""
    return PageDerivedRender(status="none", strict_segments=((False, text),))


def strip_segments(segments: tuple[tuple[bool, str], ...]) -> tuple[tuple[bool, str], ...]:
    """What ``str.strip`` leaves of their joined text, still in ``(is_page, text)`` runs."""
    text = "".join(part for _, part in segments)
    start = len(text) - len(text.lstrip())
    end = start + len(text.strip())
    kept: list[tuple[bool, str]] = []
    for is_page, part in segments:
        kept.append((is_page, part[max(start, 0) : max(end, 0)]))
        start, end = start - len(part), end - len(part)
    return tuple(kept)


# A workflow task goal that never went through the block capture (a script-run AI fallback with no matching render,
# prompt-branch evaluation, code-block self-heal) may carry page text, so it fails closed.
NO_RENDER_RECORD = PageDerivedRender(status="unmarked", reason="no_render_record")


def _parameter_root_class(parameter: Any, ctx: WorkflowRunContext, in_page_loop: bool) -> RootClass | None:
    """None for a customer-configured parameter."""
    if isinstance(parameter, OutputParameter):
        return "output_key"
    if isinstance(parameter, ContextParameter):
        # A loop copies each iterated item into its children's ContextParameters whatever their source names,
        # and the value stays in the run context after the loop ends.
        if in_page_loop or parameter.key in ctx.page_derived_context_keys:
            return "loop_value"
        return _parameter_root_class(parameter.source, ctx, in_page_loop)
    # A triggered run's workflow parameters carry the parent's payload, which the parent may render from a page.
    if isinstance(parameter, WorkflowParameter) and ctx.parent_workflow_run_id:
        return "parent_run_parameter"
    return None


def classify_roots(
    names: set[str], ctx: WorkflowRunContext, block_label: str | None, env: SandboxedEnvironment
) -> dict[str, RootClass]:
    """The page-derived roots among ``names``, mirroring how ``template_data`` is assembled for a block."""
    metadata = ctx.get_block_metadata(block_label)
    in_page_loop = block_label is not None and block_label in ctx.page_derived_loop_labels
    page: dict[str, RootClass] = {}
    for name in names:
        if name in RUN_OUTPUT_ROOTS:
            page[name] = "run_outputs"
        elif name in LOOP_VALUE_ROOTS and name in metadata:
            if in_page_loop:
                page[name] = "loop_value"
        elif name == block_label:
            if in_page_loop:
                page[name] = "loop_value"
            elif name in ctx.values:
                page[name] = "block_label"
        # Before parameters: a finished block's output overwrites a same-named parameter's value in ctx.values.
        elif name in ctx.workflow_run_outputs or name in ctx.carried_block_labels:
            page[name] = "block_label"
        elif name in ctx.parameters:
            if (root_class := _parameter_root_class(ctx.parameters[name], ctx, in_page_loop)) is not None:
                page[name] = root_class
        elif name in ctx.values:
            page[name] = "output_key" if name.endswith("_output") else "block_label"
        elif name in RUN_META_ROOTS or name in env.globals:
            continue
        else:
            page[name] = "unknown"
    return page


def _event_filled(parameter: Any, ctx: WorkflowRunContext) -> bool:
    """Whether an event filled the input that ``parameter`` reads, or the list from which a loop copied its value."""
    if isinstance(parameter, ContextParameter) and parameter.key in ctx.event_filled_context_keys:
        return ctx.event_filled_context_keys[parameter.key]
    while isinstance(parameter, ContextParameter):
        parameter = parameter.source
        # An alias of an alias can hold what that one held before a loop wrote it, or after: either one counts.
        if ctx.event_filled_context_keys.get(parameter.key):
            return True
    return parameter is not None and parameter.key in ctx.event_inputs


def _reads_event_input(name: str, ctx: WorkflowRunContext, block_label: str | None, env: SandboxedEnvironment) -> bool:
    """Whether an event filled the input that ``name`` reads in a block, also through an alias or a loop over it."""
    if name not in LOOP_VALUE_ROOTS and name != block_label:
        return name in ctx.event_inputs or _event_filled(ctx.parameters.get(name), ctx)
    # Imported here because workflow blocks import this module.
    from skyvern.forge.sdk.workflow.models.block import ForLoopBlock, get_all_blocks

    blocks = get_all_blocks(ctx.workflow.workflow_definition.blocks) if ctx.workflow is not None else []
    loops = [block for block in blocks if isinstance(block, ForLoopBlock)]
    loop = next((loop for loop in loops if any(child.label == block_label for child in loop.loop_blocks)), None)
    return loop is None or loop_source_is_event_filled(
        loop.loop_over, loop.loop_variable_reference, ctx, loop.label, env
    )


def loop_source_is_event_filled(
    loop_over: Any,
    loop_variable_reference: str | None,
    ctx: WorkflowRunContext,
    loop_label: str,
    env: SandboxedEnvironment,
) -> bool:
    """``loop_source_is_page_derived`` for the inputs that an event filled."""
    if not ctx.event_inputs:
        return False
    if loop_variable_reference:
        try:
            names = get_jinja_template_variable_roots("{{ " + loop_variable_reference.strip(" {}") + " }}", env)
        except Exception:
            return True
        return any(_reads_event_input(name, ctx, loop_label, env) for name in names)
    return _event_filled(loop_over, ctx)


def classify_goal_roots(
    names: set[str], ctx: WorkflowRunContext, block_label: str | None, env: SandboxedEnvironment
) -> dict[str, RootClass]:
    """``classify_roots`` where only the customer's own words count: in the goal fields and the system prompt that Task
    V3 reads, and in the address where it may type a password. A stranger can have written what an event filled in."""
    page = classify_roots(names, ctx, block_label, env)
    if not ctx.event_inputs:
        return page
    filled = {name for name in names - page.keys() if _reads_event_input(name, ctx, block_label, env)}
    return {**page, **dict.fromkeys(filled, "event_parameter")}


def loop_source_is_page_derived(
    loop_over: Any,
    loop_variable_reference: str | None,
    ctx: WorkflowRunContext,
    loop_label: str,
    env: SandboxedEnvironment,
) -> bool:
    # Same precedence as ForLoopBlock.get_loop_over_parameter_values: the reference wins over loop_over.
    if loop_variable_reference:
        try:
            names = get_jinja_template_variable_roots("{{ " + loop_variable_reference.strip(" {}") + " }}", env)
        except Exception:
            return True
        return bool(classify_roots(names, ctx, loop_label, env))
    in_page_loop = loop_label in ctx.page_derived_loop_labels
    return loop_over is None or _parameter_root_class(loop_over, ctx, in_page_loop) is not None


def _spans(marked: str, open_: str, close: str) -> tuple[tuple[bool, str], ...]:
    """``(is_page, text)`` segments; raises ValueError unless every sentinel pair is balanced and flat."""
    # Every second one stood between a pair.
    texts = re.split(f"{open_}(.*?){close}", marked, flags=re.DOTALL)
    if any(sentinel in text for text in texts for sentinel in (open_, close)):
        raise ValueError("unbalanced or nested")
    return tuple((place % 2 == 1, text) for place, text in enumerate(texts) if place % 2 or text)


def _reads(node: nodes.Node, names: Collection[str]) -> bool:
    # find_all yields descendants only, so a bare `{{ name }}` has to be checked on the node itself.
    return any(isinstance(n, nodes.Name) and n.name in names for n in (node, *node.find_all(nodes.Name)))


def _bound_values(node: nodes.Node) -> list[nodes.Node]:
    """What a binding construct assigns from: a name bound from any of these carries its taint."""
    if isinstance(node, nodes.Assign):
        return [node.node]
    if isinstance(node, nodes.AssignBlock):
        return list(node.body)
    if isinstance(node, nodes.For):
        return [node.iter]
    return list(node.values)


def _instrument(ast: nodes.Template, page_roots: set[str], data_line: int = 0) -> None:
    def marker(child: nodes.Expr) -> str | None:
        if data_line and child.lineno >= data_line:
            return _MARK_DATA
        return _MARK if _reads(child, page_roots) else None

    for output in ast.find_all(nodes.Output):
        output.nodes = [
            child
            if isinstance(child, nodes.TemplateData) or (name := marker(child)) is None
            else nodes.Call(nodes.Name(name, "load", lineno=child.lineno), [child], [], None, None, lineno=child.lineno)
            for child in output.nodes
        ]


def _immutable_twin(env: SandboxedEnvironment) -> ImmutableWorkflowSandboxedEnvironment:
    """``env``'s configuration (filters, globals, undefined, finalize) under a sandbox that refuses list/dict/set
    mutation, so the second render cannot repeat a side effect of the primary on the run's shared values."""
    twin = _IMMUTABLE_TWINS.get(env)
    if twin is None:
        twin = env.overlay(cache_size=0)
        twin.__class__ = ImmutableWorkflowSandboxedEnvironment
        _IMMUTABLE_TWINS[env] = twin
    return twin


def render_page_derived(
    raw: str,
    primary: str,
    env: SandboxedEnvironment,
    template_data: dict[str, Any],
    ctx: WorkflowRunContext,
    block_label: str | None,
    appended_data: tuple[int, Mapping[str, RootClass]] | None = None,
) -> PageDerivedRender:
    """Classify ``raw``'s roots and, when any is page-derived, produce the checked marked render.

    ``appended_data`` is ``(first source line, roots)`` of data appended to the text: every expression from that line
    on is marked as data, whatever it reads, and the text before it reads as it does alone."""
    data_line, data_roots = appended_data or (0, {})
    ast = env.parse(raw)
    # Also a name that Jinja defines, like `range`: a value of the run with that name wins when the template renders.
    names = get_jinja_template_variable_roots(raw, env)
    page_classes = classify_goal_roots(names, ctx, block_label, env)
    data_classes = {name: cls for name, cls in data_roots.items() if name not in page_classes}
    root_classes = {**data_classes, **page_classes}
    if not root_classes:
        return owner_render(primary)

    def unmarked(reason: str) -> PageDerivedRender:
        return PageDerivedRender(status="unmarked", reason=reason, root_classes=root_classes)

    # A subclass may override sandbox policy that the immutable twin would silently drop.
    if type(env) is not WorkflowSandboxedEnvironment:
        return unmarked("unsupported_environment")
    page_roots = set(page_classes)
    # Appended data is marked by line, so only page roots read before it can hide in a construct.
    read_before_data = {
        n.name for n in ast.find_all(nodes.Name) if n.name in page_roots and not (data_line and n.lineno >= data_line)
    }
    if read_before_data and any(True for _ in ast.find_all(_UNSUPPORTED_NODES)):
        return unmarked("unsupported_construct")
    if rebinds := any(
        _reads(bound, page_roots) for node in ast.find_all(_BINDING_NODES) for bound in _bound_values(node)
    ):
        # Any name can hold the page's text then.
        page_roots = {name.name for name in ast.find_all(nodes.Name)}
    # Unpredictable per render, so no page value can carry a sentinel and push its field to the unmarked presentation.
    token = secrets.token_hex(16)
    open_, close, bare = sentinels = OPEN + token, CLOSE + token, BARE + token
    forged = any(sentinel in primary for sentinel in sentinels)

    def mark(value: Any) -> str:
        nonlocal forged
        text = str(value)
        if not text or value is None or isinstance(value, (bool, int, float, Undefined)):
            return bare + text + bare
        if any(sentinel in text for sentinel in sentinels):
            forged = True
        return open_ + text + close

    data_marks = 0

    def mark_data(value: Any) -> str:
        # An empty value still gets its (empty) span, so the first data span always opens the appended data.
        nonlocal forged, data_marks
        text = "" if isinstance(value, Undefined) else str(value)
        if any(sentinel in text for sentinel in sentinels):
            forged = True
        data_marks += 1
        return open_ + text + close

    _instrument(ast, page_roots, data_line)
    twin = _immutable_twin(env)
    ast.set_environment(twin)
    try:
        # A mutating call raises SecurityError here, which fails closed below.
        marked = twin.from_string(ast).render({**template_data, _MARK: mark, _MARK_DATA: mark_data})
    except Exception:
        return unmarked("marked_render_error")
    if forged:
        return unmarked("forged_sentinel")
    try:
        segments = _spans(marked.replace(bare, ""), open_, close)
        strict_segments = _spans(re.sub(f"{bare}(.*?){bare}", rf"{open_}\1{close}", marked), open_, close)
    except ValueError:
        return unmarked("render_mismatch")
    if "".join(text for _, text in segments) != primary:
        return unmarked("render_mismatch")
    if rebinds:
        return replace(unmarked("unsupported_construct"), strict_segments=strict_segments)
    before_data = list(segments)
    if data_marks:
        # Appended data renders last, so its spans are the final ones; the literal text that opens its first line is
        # the appender's, not the owner's.
        first_data = [i for i, (is_page, _) in enumerate(segments) if is_page][-data_marks]
        before_data = list(segments[:first_data])
        opening = JINJA_NEWLINE_RE.split(raw)[data_line - 1].split(env.variable_start_string, 1)[0]
        if before_data and not before_data[-1][0] and before_data[-1][1].endswith(opening):
            before_data[-1] = (False, before_data[-1][1][: len(before_data[-1][1]) - len(opening)])
    sole = any(is_page for is_page, _ in before_data) and all(
        is_page or not text.strip() for is_page, text in before_data
    )
    kept: list[tuple[bool, str]] = []
    for is_page, text in segments:
        if not text:
            continue
        if kept and not is_page and not kept[-1][0]:
            kept[-1] = (False, kept[-1][1] + text)
        else:
            kept.append((is_page, text))
    segments = tuple(kept)
    return PageDerivedRender(
        status="sole" if sole else "marked",
        segments=segments,
        root_classes=root_classes,
        strict_segments=strict_segments,
    )
