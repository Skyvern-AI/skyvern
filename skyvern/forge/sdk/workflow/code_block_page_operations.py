"""What code that runs in the server's own process can read from the browser objects it holds."""

from __future__ import annotations

import ast
import functools
import inspect
import re
from collections.abc import Callable, Collection
from pathlib import PurePath
from types import AsyncGeneratorType, CoroutineType, GeneratorType, MethodType, ModuleType
from typing import Any

from playwright._impl._async_base import AsyncEventInfo
from playwright.async_api import _generated

from skyvern.forge.sdk.workflow.code_block_first_navigation import FirstNavigationGate
from skyvern.forge.sdk.workflow.code_block_safety import (
    DISK_WRITE_KWARGS,
    DISK_WRITE_METHODS,
    REFUSED_PAGE_OPERATIONS,
    _script_bindings,
)
from skyvern.forge.sdk.workflow.models.code_block_recorder import (
    RecordingLocator,
    RecordingPage,
    cover_unrecorded_typing,
)

_STAND_INS = ("skyvern.webeye.", RecordingPage.__module__, FirstNavigationGate.__module__)
# The driver's name for each stand-in of ours whose class has another name.
_STAND_IN_KINDS = {
    "RecordingPage": "Page",
    "FirstNavigationGate": "Page",
    "RecordingFrame": "Frame",
    "RecordingBrowserContext": "BrowserContext",
    "RecordingKeyboard": "Keyboard",
    "RecordingLocator": "Locator",
    "_RecordingEventInfo": "AsyncEventInfo",
    "EventInfo": "AsyncEventInfo",
    "NetworkResponse": "Response",
    "NetworkRequest": "Request",
}
_SUPPORTED_KINDS = frozenset(
    {
        "APIRequestContext",
        "APIResponse",
        "AsyncEventInfo",
        "BrowserContext",
        "Clock",
        "ConsoleMessage",
        "Credentials",
        "Debugger",
        "Dialog",
        "Disposable",
        "Download",
        "ElementHandle",
        "FileChooser",
        "Frame",
        "FrameLocator",
        "JSHandle",
        "Keyboard",
        "Locator",
        "Mouse",
        "Page",
        "Request",
        "Response",
        "Route",
        "Screencast",
        "Touchscreen",
        "Video",
        "WebError",
        "WebSocket",
        "WebSocketRoute",
        "WebStorage",
        "Worker",
    }
)
# What a tab, frame or worker of an extension, of the browser itself or of a local file still answers: nothing that
# reads its content or runs a script in it.
_SERVED_OUTSIDE_THE_WEB = frozenset(
    {
        "bring_to_front",
        "child_frames",
        "close",
        "context",
        "frames",
        "go_back",
        "go_forward",
        "goto",
        "is_closed",
        "is_detached",
        "main_frame",
        "name",
        "on",
        "once",
        "opener",
        "page",
        "parent_frame",
        "remove_listener",
        "set_default_navigation_timeout",
        "set_default_timeout",
        "set_viewport_size",
        "title",
        "url",
        "viewport_size",
        "wait_for_load_state",
        "wait_for_timeout",
        "wait_for_url",
    }
)
# The driver opens localhost:3000 over http.
_OTHER_ADDRESS = re.compile(
    r"(?!(?:view-source:)?(?:https?|data|blob|chrome-error):|localhost:|about:(?:blank|srcdoc)(?:[?#]|$))"
    r"[a-z][a-z0-9+.-]*:",
    re.ASCII | re.IGNORECASE,
)
# What a suspended call waits for belongs to the event loop.
_SUSPENDED_CALLS = (AsyncGeneratorType, CoroutineType, GeneratorType)
_ATTACH_FILE = "use attach_authorized_file(page, file, selector) or an in-memory payload"
_REPLACEMENTS = {
    "browser": "use page or page.context",
    "new_cdp_session": "use page.evaluate(...)",
    "route_from_har": "use page.route(...) with route.fulfill(body=...)",
    "save_as": (
        "every finished download is saved in the run's files. click_and_claim_download(page, selector) downloads a "
        "file and returns its name in the run's files"
    ),
}


class UnsupportedPageOperation(Exception):
    """A page operation that a code block may not use."""


def _refusal(operation: str, hint: str | None = None) -> UnsupportedPageOperation:
    return UnsupportedPageOperation(f"{operation} is not supported in a code block" + (f"; {hint}" if hint else ""))


def _is_web_address(url: str) -> bool:
    # A browser drops control characters and spaces in front of an address, and tabs and line breaks inside it.
    return not _OTHER_ADDRESS.match(re.sub(r"^[\x00-\x20]+|[\t\n\r]", "", url))


def _web_address(url: Any) -> Any:
    if not issubclass(type(url), str):
        return url
    # An exact copy, so that the driver reads the address that was checked.
    url = str.__str__(url)
    if not _is_web_address(url):
        raise _refusal("A goto to this address", "use a web address")
    return url


def _data(value: Any, hint: str = _ATTACH_FILE) -> dict[str, Any]:
    if not issubclass(type(value), dict):
        raise _refusal("A file path", hint)
    return dict(value)


def _in_memory_files(files: Any) -> list[dict[str, Any]]:
    return [_data(item) for item in (files if issubclass(type(files), list | tuple) else [files])]


def _in_memory_drop(payload: Any) -> dict[str, Any]:
    payload = _data(payload)
    return payload if payload.get("files") is None else {**payload, "files": _in_memory_files(payload["files"])}


# Operations with an argument to check: its name and the check.
_CHECKED_ARGUMENTS: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "drop": ("payload", _in_memory_drop),
    "goto": ("url", _web_address),
    "set_files": ("files", _in_memory_files),
    "set_input_files": ("files", _in_memory_files),
    "set_storage_state": ("storage_state", functools.partial(_data, hint="pass the storage state itself")),
}


@functools.cache
def _checked_method(kind: str, name: str) -> Callable[..., Any] | None:
    """The method with a check of each call in front, or None when a call has nothing to check."""
    stock = getattr(getattr(_generated, kind, None), name, None)
    argument, check = _CHECKED_ARGUMENTS.get(name, ("", None))
    # The path of clear_cookies filters cookies; every other one names a file.
    takes_a_file = name != "clear_cookies" and (
        stock is None or not DISK_WRITE_KWARGS.isdisjoint(inspect.signature(stock).parameters)
    )
    if check is None and not takes_a_file:
        return None
    position = 1 if name == "set_input_files" and kind in ("Page", "Frame") else 0

    def method(target: Any, /, *args: Any, **kwargs: Any) -> Any:
        # Exact keys, so that the driver matches the names that were checked.
        kwargs = {str.__str__(key): value for key, value in kwargs.items()}
        if any(kwargs.get(key) is not None for key in DISK_WRITE_KWARGS):
            raise _refusal(f"{kind}.{name}(path=...)", "leave path out, or pass the content itself")
        if check and len(args) > position:
            args = (*args[:position], check(args[position]), *args[position + 1 :])
        elif check and argument in kwargs:
            kwargs[argument] = check(kwargs[argument])
        return getattr(target, name)(*args, **kwargs)

    return functools.update_wrapper(method, stock) if stock else method


def _browser_kind(cls: type) -> str | None:
    """The driver's name for a browser object's class, or None for any other object."""
    module = cls.__module__
    if (module == "builtins" and cls is not ModuleType) or issubclass(cls, BaseException):
        return None
    if issubclass(cls, ModuleType) or any(
        base.__module__.partition(".")[0] in ("asyncio", "_asyncio", "uvloop") for base in cls.__mro__
    ):
        raise _refusal(cls.__name__)
    if not module.startswith(("playwright.", "patchright.", *_STAND_INS)):
        return None
    kind = _STAND_IN_KINDS.get(cls.__name__, cls.__name__)
    if kind not in _SUPPORTED_KINDS or ("._impl." in module and kind != "AsyncEventInfo"):
        raise _refusal(kind)
    return kind


_TYPING_METHODS = frozenset({"fill", "press_sequentially", "type"})


@functools.cache
def _covered_method(kind: str, name: str) -> Callable[..., Any]:
    """The method with a cover for the field in front, for a call that types a secret of the run."""

    async def method(target: Any, /, *args: Any, **kwargs: Any) -> Any:
        await cover_unrecorded_typing(target, name, args, kwargs)
        return await getattr(target, name)(*args, **kwargs)

    stock = getattr(getattr(_generated, kind, None), name, None)
    return functools.update_wrapper(method, stock) if stock else method


def read_page_member(target: Any, name: str) -> Any:
    """Read ``target.name`` for block code, which has no other way to reach a member."""
    cls = type(target)
    kind = _browser_kind(cls)
    if kind is None:
        if issubclass(cls, PurePath) and not hasattr(PurePath, name):
            raise _refusal(f"Path.{name}", "use click_and_claim_download(page, selector) and read_document_text(file)")
        if cls in _SUSPENDED_CALLS and name.startswith(("ag_", "cr_", "gi_")):
            raise _refusal(f"{cls.__name__}.{name}")
        return getattr(target, name)
    # Our stand-ins carry members for the platform's own use. RecordingLocator has none, and stands for three kinds.
    if cls.__module__.startswith(_STAND_INS) and cls is not RecordingLocator:
        stock = AsyncEventInfo if kind == "AsyncEventInfo" else getattr(_generated, kind)
        if not hasattr(stock, name):
            raise AttributeError(f"'{kind}' object has no attribute '{name}'")
    if name in REFUSED_PAGE_OPERATIONS or name in DISK_WRITE_METHODS:
        raise _refusal(f"{kind}.{name}", _REPLACEMENTS.get(name))
    if kind in ("Page", "Frame", "Worker") and name not in _SERVED_OUTSIDE_THE_WEB:
        # The first-navigation stand-in has no address yet.
        url = getattr(target, "url", None)
        if isinstance(url, str) and not _is_web_address(url):
            raise _refusal(f"{kind}.{name} outside a web page")
    value = getattr(target, name)
    if not callable(value):
        return value
    unrecorded_typing = name in _TYPING_METHODS and cls not in (RecordingLocator, RecordingPage)
    # A bound method, because the driver finds a listener again by its object and name.
    method = _covered_method(kind, name) if unrecorded_typing else _checked_method(kind, name)
    return MethodType(method, target) if method else value


def writable_target(target: Any) -> Any:
    """The object whose attribute block code sets; the platform's own helpers rely on what a browser object holds."""
    cls = type(target)
    if issubclass(cls, PurePath) or cls in _SUSPENDED_CALLS or _browser_kind(cls):
        raise _refusal(f"Setting an attribute of a {cls.__name__}")
    return target


def _on_the_line_of(member: ast.Attribute, node: ast.expr) -> ast.expr:
    """Python reports a member in a chain over several lines on the line of its name, not where the chain starts."""
    if member.end_lineno is not None and member.end_col_offset is not None and node.lineno != member.end_lineno:
        node.lineno, node.col_offset = member.end_lineno, member.end_col_offset - len(member.attr)
    return node


class RoutePageMemberReads(ast.NodeTransformer):
    """Sends each member that block code names through read_page_member or writable_target.

    ``@read`` and ``@writable`` are names that source code cannot spell, so a block can neither call nor replace them.
    """

    def __init__(self, tree: ast.AST, reserved_names: Collection[str]) -> None:
        bindings = _script_bindings(tree)[2]
        # A decorator can put another class under the name.
        self._own_classes = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef)
            and not node.decorator_list
            and bindings[node.name] == 1
            and node.name not in reserved_names
        }

    def visit_Attribute(self, node: ast.Attribute) -> ast.expr:
        value = self.visit(node.value)
        if isinstance(node.ctx, ast.Load):
            read = ast.Call(ast.Name("@read", ast.Load()), [value, ast.Constant(node.attr)], [])
            return _on_the_line_of(node, ast.copy_location(read, node))
        node.value = ast.copy_location(ast.Call(ast.Name("@writable", ast.Load()), [value], []), value)
        return node

    def visit_Call(self, node: ast.Call) -> ast.expr:
        method = node.func
        self.generic_visit(node)
        return _on_the_line_of(method, node) if isinstance(method, ast.Attribute) else node

    def visit_match_case(self, node: ast.match_case) -> ast.match_case:
        # A pattern reads members itself and cannot hold a call, so it may read only from the block's own classes. The
        # name of a class in it gives the block nothing but the answer whether the value is of that class.
        for part in ast.walk(node.pattern):
            owners: list[ast.expr] = []
            if isinstance(part, ast.MatchClass) and part.kwd_attrs:
                owners = [part.cls]
            elif isinstance(part, ast.MatchValue) and isinstance(part.value, ast.Attribute):
                owners = [part.value.value]
            elif isinstance(part, ast.MatchMapping):
                owners = [key.value for key in part.keys if isinstance(key, ast.Attribute)]
            for owner in owners:
                if not isinstance(owner, ast.Name) or owner.id not in self._own_classes:
                    raise _refusal("Reading a member in a match pattern", "use an if statement")
        if node.guard:
            node.guard = self.visit(node.guard)
        node.body = [self.visit(statement) for statement in node.body]
        return node
