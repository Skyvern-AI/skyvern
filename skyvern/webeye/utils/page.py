from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import dataclasses
import functools
import gc
import json
import re
import time
import urllib.parse
import weakref
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from html import escape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypeVar

import structlog
from opentelemetry import trace as otel_trace
from PIL import Image
from playwright._impl._errors import Error as PlaywrightError
from playwright.async_api import CDPSession, ElementHandle, Frame, Locator, Page

from skyvern.config import settings as readiness_settings
from skyvern.constants import PAGE_CONTENT_TIMEOUT, SKYVERN_DIR
from skyvern.exceptions import (
    ActionDeadlineExceeded,
    ElementTreeBuildFailed,
    FailedToTakeScreenshot,
    ScreenshotPageHasNoDrawnArea,
    ScreenshotTargetClosed,
    SkyvernPageAnalysisTimeout,
)
from skyvern.forge.sdk.browser_action_preflight import policy_observation_enabled, record_observed_tabs
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.trace import apply_context_attrs, traced, traced_span
from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.action_deadline import cancellable_driver_call, under_action_deadline
from skyvern.webeye.browser_driver_errors import is_driver_error, is_driver_timeout_error
from skyvern.webeye.browser_engine import SKYCDP_ENGINE_NAME, BrowserEngineSelection
from skyvern.webeye.browser_errors import BrowserTargetClosedError
from skyvern.webeye.browser_health import BrowserOperation, frame_kind_of
from skyvern.webeye.browser_object_predicates import is_page_like
from skyvern.webeye.browser_runtime_events import (
    BrowserRuntimeLogContext,
    ScreenshotFailureOutcome,
    log_screenshot_failure,
)
from skyvern.webeye.main_world_eval import evaluate_in_main_world, get_main_world_prefix
from skyvern.webeye.navigation import redact_url_secrets
from skyvern.webeye.utils._html_content import read_html
from skyvern.webeye.utils.flutter_semantics import FLUTTER_STATE_JS, FlutterSemanticsState

if TYPE_CHECKING:
    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()


def mask_otp_values_in_html(source: str) -> str:
    """Mask marked inputs and successor box groups before HTML is retained."""
    if "data-skyvern-otp-" not in source.lower():
        return source
    offsets = [0, *[match.end() for match in re.finditer("\n", source)]]
    void_tags = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    class InputValueRedactor(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.minimum = 0
            self.part_sizes: set[str] = set()
            self.nodes: list[dict[str, Any]] = []
            self.stack: list[int] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attributes = dict(attrs)
            if tag == "html":
                try:
                    self.minimum = int(attributes.get("data-skyvern-otp-filled") or "0")
                except ValueError:
                    self.minimum = 0
                self.part_sizes = set((attributes.get("data-skyvern-otp-parts") or "").split())
            size = 0
            if tag == "input":
                raw_maxlength = attributes.get("maxlength")
                try:
                    maxlength = int(raw_maxlength) if raw_maxlength and raw_maxlength.strip() else None
                except ValueError:
                    maxlength = -1
                pattern = attributes.get("pattern") or ""
                digit_constraint = (
                    (attributes.get("inputmode") or "").lower() in {"numeric", "decimal"}
                    or "digit" in pattern.lower()
                    or "\\d" in pattern
                    or "[0-9]" in pattern
                    or bool(re.fullmatch(r"[0-9]+", pattern))
                )
                if (attributes.get("type") or "text").lower() in {"text", "number", "tel", "password"} and (
                    maxlength == 1 or maxlength is None and digit_constraint
                ):
                    size = 1
                elif maxlength is not None and str(maxlength) in self.part_sizes:
                    size = maxlength
            line, column = self.getpos()
            self.nodes.append(
                {
                    "tag": tag,
                    "attrs": attrs,
                    "parent": self.stack[-1] if self.stack else None,
                    "eligible": size > 0,
                    "count": size,
                    "start": offsets[line - 1] + column,
                    "raw": self.get_starttag_text() or "",
                    "group": False,
                }
            )
            if tag not in void_tags:
                self.stack.append(len(self.nodes) - 1)

        def handle_endtag(self, tag: str) -> None:
            for index in range(len(self.stack) - 1, -1, -1):
                if self.nodes[self.stack[index]]["tag"] == tag:
                    del self.stack[index:]
                    break

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.handle_starttag(tag, attrs)
            if tag not in void_tags:
                self.handle_endtag(tag)

    parser = InputValueRedactor()
    parser.feed(source)
    # Count once bottom-up, then propagate group membership once top-down.
    for node in reversed(parser.nodes):
        if node["parent"] is not None:
            parser.nodes[node["parent"]]["count"] += node["count"]
    parts: list[str] = []
    previous_end = 0
    for node in parser.nodes:
        parent = parser.nodes[node["parent"]] if node["parent"] is not None else None
        inherited = parent is not None and parent["group"]
        own_group = parser.minimum >= 2 and node["count"] >= parser.minimum
        node["group"] = False if node["tag"] in {"html", "body"} else own_group or (inherited and node["tag"] != "form")
        attrs = dict(node["attrs"])
        if node["tag"] != "input" or not ("data-skyvern-otp-box" in attrs or node["eligible"] and inherited):
            continue
        value = attrs.get("value")
        reflecting = {"value", "aria-valuenow", "aria-valuetext", "data-value", "defaultvalue"}
        if (value is not None and attrs.get("placeholder") == value) or re.fullmatch(
            r"[0-9]+", attrs.get("placeholder") or ""
        ):
            reflecting.add("placeholder")
        masked_attrs = [
            name
            if attr_value is None
            else f'{name}="{escape("*" * len(attr_value) if name in reflecting else attr_value, quote=True)}"'
            for name, attr_value in node["attrs"]
        ]
        ending = "/>" if node["raw"].endswith("/>") else ">"
        parts.extend((source[previous_end : node["start"]], f"<input {' '.join(masked_attrs)}{ending}"))
        previous_end = node["start"] + len(node["raw"])
    parts.append(source[previous_end:])
    return "".join(parts)


SECRET_VISUAL_MASK_STYLE_ID = "skyvern-secret-mask-style"
SECRET_VISUAL_MASK_ATTRIBUTE = "data-skyvern-secret-mask"
SECRET_VISUAL_MASK_CSS_RULE = '[data-skyvern-secret-mask="true"] { -webkit-text-security: disc !important; }'
SECRET_VISUAL_MASK_BLUR_FILTER = "blur(6px)"

# For an editable element whose text the page has to keep: dots change its innerText, which a site can send. A black
# box at any text size, and transparent text where it sticks out: a clip or a mask would take the clicks there away.
_SECRET_VISUAL_BOX_ATTRIBUTE = "data-skyvern-secret-box"
_SECRET_VISUAL_BOX_CSS = (
    "background: #000 !important; filter: brightness(0) !important; transition: none !important; "
    "-webkit-text-fill-color: transparent !important; text-shadow: none !important;"
)
_SECRET_VISUAL_MASK_STYLESHEET = (
    f'{SECRET_VISUAL_MASK_CSS_RULE} [{_SECRET_VISUAL_BOX_ATTRIBUTE}="true"] {{ {_SECRET_VISUAL_BOX_CSS} }}'
)

_SECRET_VISUAL_MASK_BODY = f"""
    const ownerDocument = element.ownerDocument;
    if (!ownerDocument) {{
        return;
    }}

    const root = element.getRootNode();
    const isShadowRoot = root instanceof ShadowRoot;
    let style = root.querySelector({json.dumps(f"#{SECRET_VISUAL_MASK_STYLE_ID}")});
    if (!style) {{
        style = ownerDocument.createElement("style");
        style.id = {json.dumps(SECRET_VISUAL_MASK_STYLE_ID)};
        if (isShadowRoot) {{
            root.appendChild(style);
        }} else {{
            (ownerDocument.head || ownerDocument.documentElement).appendChild(style);
        }}
    }}
    style.textContent = {json.dumps(_SECRET_VISUAL_MASK_STYLESHEET)};

    const box = 'input[maxlength="1"]';
    for (const field of everyBox && element.matches(box) ? root.querySelectorAll(box) : [element]) {{
        if (keepText && !field.matches("input, textarea")) {{
            field.setAttribute({json.dumps(_SECRET_VISUAL_BOX_ATTRIBUTE)}, "true");
            field.style.cssText += {json.dumps(_SECRET_VISUAL_BOX_CSS)};
            continue;
        }}
        field.setAttribute({json.dumps(SECRET_VISUAL_MASK_ATTRIBUTE)}, "true");

        const fieldTagName = field.tagName ? field.tagName.toLowerCase() : "";
        if (fieldTagName !== "input" && fieldTagName !== "textarea") {{
            field.style.filter = {json.dumps(SECRET_VISUAL_MASK_BLUR_FILTER)};
        }} else {{
            // Also set through the CSSOM, which a CSP that refuses the injected <style> does not block.
            field.style.setProperty("-webkit-text-security", "disc", "important");
        }}
    }}
"""

SECRET_VISUAL_MASK_SCRIPT = f"""
    (element, everyBox = false, keepText = false) => {{
        // Text aimed at a label, or at something inside one, lands in the control the label names.
        if (!element.isContentEditable && !["INPUT", "TEXTAREA", "SELECT"].includes(element.tagName)) {{
            const label = element.closest ? element.closest("label") : null;
            if (label && label.control) {{
                element = label.control;
            }}
        }}
        {_SECRET_VISUAL_MASK_BODY}
    }}
"""

# For a whole code that goes into the first box: a page with a box for each character spreads it over all of them.
SECRET_VISUAL_MASK_EVERY_BOX_SCRIPT = f"(element) => ({SECRET_VISUAL_MASK_SCRIPT})(element, true)"
SECRET_VISUAL_MASK_KEEP_TEXT_SCRIPT = f"(element) => ({SECRET_VISUAL_MASK_SCRIPT})(element, true, true)"

# A focused element inside an open shadow root leaves only its host active in the document.
_FOCUSED_ELEMENT_JS = """
        let element = document.activeElement;
        while (element && element.shadowRoot && element.shadowRoot.activeElement) {
            element = element.shadowRoot.activeElement;
        }
"""

_FOCUSED_ELEMENT_SCRIPT = f"() => {{ {_FOCUSED_ELEMENT_JS} return element; }}"

_SECRET_VISUAL_MASK_ACTIVE_ELEMENT_SCRIPT = f"""
    ([skipPasswordInput, everyBox, keepText] = [true, false, false]) => {{
        {_FOCUSED_ELEMENT_JS}
        if (!element) {{
            return false;
        }}

        const activeElementTagName = element.tagName ? element.tagName.toLowerCase() : "";
        // With nothing focused the body is active, and a frame element is active while focus is inside
        // it: masking either would blur the whole page or frame instead of a field.
        if (["body", "html", "iframe", "frame"].includes(activeElementTagName)) {{
            return false;
        }}
        if (
            skipPasswordInput
            && activeElementTagName === "input"
            && String(element.getAttribute("type") || "").toLowerCase() === "password"
        ) {{
            return true;
        }}

        {_SECRET_VISUAL_MASK_BODY}
        return true;
    }}
"""


async def apply_secret_visual_mask_to_active_element(
    page: Page, *, skip_password_input: bool = True, every_box: bool = False, keep_text: bool = False
) -> None:
    try:
        # A focused field inside a frame leaves only the frame element active in the parent document, so follow
        # focus down to the document that holds the field. Each step enters a child frame, so the walk ends.
        frame = page.main_frame
        while True:
            active = await frame.evaluate_handle(_FOCUSED_ELEMENT_SCRIPT)
            element = active.as_element()
            child = await element.content_frame() if element is not None else None
            await active.dispose()
            if child is None:
                break
            frame = child
        if not await SkyvernFrame.evaluate(
            frame=frame,
            expression=_SECRET_VISUAL_MASK_ACTIVE_ELEMENT_SCRIPT,
            arg=[skip_password_input, every_box, keep_text],
        ):
            LOG.info("Secret visual mask found no focused field to mask")
    except Exception:
        LOG.warning("Failed to apply secret visual mask to active element", exc_info=True)


_SECRET_VISUAL_MASK_TIMEOUT_MS = 2000


# The step engine's Mask Secrets rule leaves a password box alone, since it already hides its value. Follows a label to
# its control first, as the mask itself does.
_IS_PASSWORD_INPUT_SCRIPT = """(el) => {
  if (!el.isContentEditable && !["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName)) {
    const label = el.closest ? el.closest("label") : null;
    if (label && label.control) el = label.control;
  }
  return el.tagName === "INPUT" && String(el.getAttribute("type")).toLowerCase() === "password";
}"""


async def apply_secret_visual_mask_to_locator(
    locator: Locator,
    *,
    timeout: float | None,
    skip_password_input: bool = False,
    every_box: bool = False,
    keep_text: bool = False,
) -> None:
    # Waits for the field as long as the write that follows would, so a late render cannot outlast the mask and
    # take the value unmasked; a field that never comes raises here, as the write would have.
    await locator.wait_for(state="attached", timeout=timeout)
    if skip_password_input:
        # A probe that fails masks the field: masking a password box is harmless, leaving a secret legible is not.
        with contextlib.suppress(Exception):
            if await locator.evaluate(_IS_PASSWORD_INPUT_SCRIPT, timeout=_SECRET_VISUAL_MASK_TIMEOUT_MS):
                return
    # A field that detaches or re-renders mid-evaluation fails the first attempt; the retry re-resolves the
    # locator to the element the write will also reach. Each attempt is capped, since the field has attached.
    script = SECRET_VISUAL_MASK_EVERY_BOX_SCRIPT if every_box else SECRET_VISUAL_MASK_SCRIPT
    if keep_text:
        script = SECRET_VISUAL_MASK_KEEP_TEXT_SCRIPT
    for attempt in range(2):
        try:
            await locator.evaluate(script, timeout=_SECRET_VISUAL_MASK_TIMEOUT_MS)
            return
        except Exception:
            if attempt:
                LOG.warning("Failed to apply secret visual mask", exc_info=True)


_SCREENSHOT_TARGET_CLOSED_MESSAGE = "Target page, context or browser has been closed"
_SELECTED_SCREENSHOT_TARGET_CLOSED_MESSAGES = (
    "target page, context or browser has been closed",
    "target closed",
    "target is closed",
    "target was closed",
    "target has been closed",
    "target was disposed",
)


async def _safe_tab_title(page: Page) -> str:
    try:
        return await asyncio.wait_for(page.title(), timeout=1.0)
    except asyncio.CancelledError:
        raise
    except Exception:
        LOG.debug("tab_title_fetch_failed", url=redact_url_secrets(page.url))
        return ""


async def build_open_tabs_context(
    browser_state: BrowserState,
    working_page: Page | None,
) -> str | None:
    if working_page is None:
        return None
    pages = await browser_state.list_valid_pages()
    # Recorded before the single-tab early return: a SWITCH_TAB judged against a stale record from
    # an earlier multi-tab prompt is exactly the mismatch the record exists to surface.
    record_observed_tabs([p.url for p in pages])
    if len(pages) <= 1:
        return None
    # Fetch titles concurrently so a few slow tabs don't add N×timeout latency to every iteration.
    titles = await asyncio.gather(*(_safe_tab_title(p) for p in pages))
    lines: list[str] = []
    for i, (p, title) in enumerate(zip(pages, titles)):
        marker = " [current]" if p == working_page else ""
        url = p.url
        if len(url) > 120:
            url = url[:117] + "..."
        if len(title) > 80:
            title = title[:77] + "..."
        entry = f"Tab {i}{marker}: {url}"
        if title:
            entry += f" ({title})"
        lines.append(entry)
    return "\n".join(lines)


async def capture_open_tab_screenshots(
    browser_state: BrowserState,
    *,
    persist: Callable[[bytes], Awaitable[None]],
    skip_single_tab: bool = False,
) -> int:
    """Screenshot every open tab and persist each frame via ``persist``; returns the count.

    Shared end-state per-tab capture. The caller's ``persist`` owns the artifact sink and type.
    ``skip_single_tab`` returns 0 when only one tab is open, for callers that already capture the
    active page separately. Best-effort: runs post-success, never raises.
    """
    config = SettingsManager.get_settings()
    captured = 0
    try:
        # max_pages=0 enumerates without list_valid_pages' close-oldest behavior, so we never
        # close the very tabs we are trying to capture.
        pages = await browser_state.list_valid_pages(max_pages=0)
        if not pages or (skip_single_tab and len(pages) <= 1):
            return 0
        per_tab_timeout = config.BROWSER_SCREENSHOT_TIMEOUT_MS / 1000
        # Overall budget so a few still-loading tabs can't stall the post-success path.
        async with asyncio.timeout(config.COMPLETION_TAB_SCREENSHOTS_TOTAL_TIMEOUT_SECONDS):
            # The cap setting is task_v2-named but governs every caller here.
            for page in pages[: config.MAX_COMPLETION_TAB_SCREENSHOTS_PER_TASK_V2]:
                frames: list[bytes] = []
                try:
                    async with asyncio.timeout(per_tab_timeout):
                        try:
                            # Front each tab so Chromium paints lazily-rendered background content.
                            await page.bring_to_front()
                        except Exception:
                            LOG.debug("Failed to bring tab to front before screenshot", exc_info=True)
                        frames = await SkyvernFrame.take_split_screenshots(
                            page=page,
                            scroll=False,
                            engine_selection=browser_state.engine_selection,
                        )
                except Exception:
                    LOG.warning("Failed to capture screenshot for an open tab", exc_info=True)
                    continue
                for frame in frames:
                    try:
                        await persist(frame)
                        captured += 1
                    except Exception:
                        LOG.warning("Failed to persist open-tab screenshot", exc_info=True)
    except Exception:
        LOG.warning("Aborted capturing open-tab screenshots", captured=captured, exc_info=True)
    return captured


_JS_TOP_LEVEL_DECL_RE = re.compile(
    r"^(?:async\s+function|function|class|let|const|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.MULTILINE,
)


def _as_element_tree_pair(result: Any) -> tuple[list[dict], list[dict]] | None:
    """The ``[elements, element_tree]`` pair a domUtils tree builder returns, or None if it didn't.

    Every builder in domUtils.js returns two lists or throws, so anything else means the JS that ran
    was not the injected bundle -- the execution context was replaced without an error reaching us,
    or the export was shadowed. Unpacking it blindly turns that into a bare TypeError at the
    assignment, which names neither the frame nor what came back. Both entries have to be lists:
    ``pop_destination_facts`` treats a non-list as empty, so a pair like ``[None, None]`` would
    otherwise reach callers as a successful build of a page with no elements.
    """
    if isinstance(result, (list, tuple)) and len(result) == 2 and all(isinstance(part, list) for part in result):
        return result[0], result[1]
    return None


def _describe_non_pair(result: Any) -> str:
    if isinstance(result, (list, tuple)):
        return f"{type(result).__name__} of {len(result)}: {[type(item).__name__ for item in result[:2]]}"
    return type(result).__name__


def _wrap_js_in_isolated_scope(script: str) -> str:
    # page.evaluate runs string scripts through a sloppy indirect eval, which hoists
    # top-level declarations into the page's global scope and throws
    # "Identifier 'X' has already been declared" when the site's own JS holds a global
    # lexical binding with the same name. Scope the script in an IIFE and export via
    # property writes, which never collide; typeof guards drop names the column-0 regex
    # matched inside block comments.
    names = sorted(set(_JS_TOP_LEVEL_DECL_RE.findall(script)))
    exports = "\n".join(f'if (typeof {name} !== "undefined") globalThis.{name} = {name};' for name in names)
    return f"(() => {{\n{script}\n{exports}\n}})();"


def load_js_script() -> str:
    # TODO: Handle file location better. This is a hacky way to find the file location.
    path = f"{SKYVERN_DIR}/webeye/scraper/domUtils.js"
    try:
        # TODO: Implement TS of domUtils.js and use the complied JS file instead of the raw JS file.
        # This will allow our code to be type safe.
        with open(path, encoding="utf-8") as f:
            return _wrap_js_in_isolated_scope(f.read())
    except FileNotFoundError as e:
        LOG.exception("Failed to load the JS script", path=path)
        raise e


JS_FUNCTION_DEFS = load_js_script()
OTP_INPUT_PRIVACY_JS = JS_FUNCTION_DEFS.split("// BEGIN OTP INPUT PRIVACY\n", 1)[1].split(
    "// END OTP INPUT PRIVACY", 1
)[0]


class _DomUtilsExpression(str):
    """A guarded built-in expression whose helpers may be bootstrapped before it runs."""


_DOM_UTILS_MISSING_RESULT_KEY = "__skyvern_dom_utils_missing__"


def _is_dom_utils_missing_result(result: Any) -> bool:
    return result == {_DOM_UTILS_MISSING_RESULT_KEY: True}


def with_dom_utils(expression: str, required_helpers: tuple[str, ...]) -> str:
    """Guard a built-in call so missing helpers are reported before the operation runs."""
    textual_enabled = SettingsManager.get_settings().ENABLE_EXP_ALL_TEXTUAL_ELEMENTS_INTERACTABLE
    context = skyvern_context.current()
    enriched_enabled = bool(context and context.enriched_tree_enabled())
    return _DomUtilsExpression(f"""(arg) => {{
        if (!{json.dumps(required_helpers)}.every((name) => typeof globalThis[name] === "function")) {{
            return {{{json.dumps(_DOM_UTILS_MISSING_RESULT_KEY)}: true}};
        }}
        window.GlobalEnableAllTextualElements = {json.dumps(textual_enabled)};
        window.GlobalEnableEnrichedElementTree = {json.dumps(enriched_enabled)};
        return ({expression})(arg);
    }}""")


_NAVIGATION_RECOVERY_MAX_ATTEMPTS = 4
_NAVIGATION_SETTLE_TIMEOUT_MS = 3000

# Custom dropdown widgets (react-select, dijit, and the like) open and commit on mousedown, so
# element.click() alone is a silent no-op on them. Precede the native click with the press/release
# pair a real click would have delivered.
_JS_CLICK_EVENT_SEQUENCE_JS = """(element) => {
    const rect = element.getBoundingClientRect();
    const init = {
        bubbles: true,
        cancelable: true,
        composed: true,
        view: element.ownerDocument.defaultView,
        button: 0,
        clientX: rect.left + rect.width / 2,
        clientY: rect.top + rect.height / 2,
    };
    const PointerEventCtor = typeof PointerEvent === "function" ? PointerEvent : MouseEvent;
    const pointerInit = {...init, pointerId: 1, pointerType: "mouse", isPrimary: true};
    element.dispatchEvent(new PointerEventCtor("pointerdown", {...pointerInit, buttons: 1}));
    element.dispatchEvent(new MouseEvent("mousedown", {...init, buttons: 1}));
    element.dispatchEvent(new PointerEventCtor("pointerup", {...pointerInit, buttons: 0}));
    element.dispatchEvent(new MouseEvent("mouseup", {...init, buttons: 0}));
    element.click();
}"""


def _is_engine_error(exc: BaseException, engine_selection: BrowserEngineSelection | None) -> bool:
    """Whether ``exc`` belongs to THIS run's selected browser-engine error family. Falls back to every
    installed Playwright-family driver's identity when no engine is pinned, because an unpinned caller
    can hold a page from either driver package the image installs; a foreign engine's error (or an
    unrelated exception) is rejected and left to propagate."""
    return engine_selection.is_engine_error(exc) if engine_selection is not None else is_driver_error(exc)


def is_engine_timeout(exc: BaseException, engine_selection: BrowserEngineSelection | None) -> bool:
    return (
        engine_selection.is_engine_timeout_error(exc) if engine_selection is not None else is_driver_timeout_error(exc)
    )


def _is_readiness_timeout(exc: BaseException, engine_selection: BrowserEngineSelection | None) -> bool:
    return isinstance(exc, (asyncio.TimeoutError, SkyvernPageAnalysisTimeout)) or is_engine_timeout(
        exc, engine_selection
    )


class HttpUrlResponse(NamedTuple):
    body: bytes
    content_type: str
    content_disposition: str


class BlobTooLargeError(Exception):
    pass


def _extract_playwright_screenshot_stage(exc: BaseException) -> str:
    """Playwright 1.46 joins call-log entries with ``-``, leaving the first one undashed; 1.58 dashes every entry."""
    _, separator, tail = str(exc).rpartition("Call log:")
    if not separator:
        return "unknown"
    stages = [line.strip().removeprefix("- ").strip() for line in tail.splitlines() if line.strip()]
    return stages[-1] if stages else "unknown"


def _is_navigation_context_lost(error_msg: str) -> bool:
    return "Execution context was destroyed" in error_msg or "Cannot find context with specified id" in error_msg


# Order-locked labels for the selectors in LOADING_INDICATOR_PROBE_JS. The JS ships back a fixed
# integer index (never a page-derived string), which is mapped to one of these labels Python-side;
# an out-of-range index collapses to "unknown". Keep this tuple in the same order as the JS array.
_LOADING_INDICATOR_SELECTOR_LABELS: tuple[str, ...] = (
    "class_spinner",
    "class_loading",
    "class_loader",
    "class_skeleton",
    "class_progress",
    "class_shimmer",
    "role_progressbar",
    "role_status_busy",
    "aria_busy",
    "aria_live_busy",
    "overlay_loading",
    "overlay_page_loading",
    "overlay_content_loading",
    "svg_spin",
    "svg_loading",
)

# Standard HTML tag allowlist. A descriptor's tag is emitted only if it is one of these low-cardinality
# names; anything else (e.g. a brand-named custom element) buckets to "custom" so no page-derived token
# crosses the boundary.
_STANDARD_HTML_TAGS: frozenset[str] = frozenset(
    {
        "div", "span", "svg", "section", "article", "aside", "main", "header", "footer", "nav",
        "ul", "ol", "li", "p", "a", "button", "img", "i", "b", "em", "strong", "small",
        "progress", "meter", "output", "form", "input", "label", "table", "tr", "td", "th",
        "tbody", "thead", "canvas", "figure", "figcaption", "path", "circle", "rect", "g", "use",
        "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd",
    }
)  # fmt: skip

_LOADING_POLL_COUNT_CAP = 1000
_LOADING_DESCRIPTOR_CHANGE_CAP = 10
_LOADING_MATCH_COUNT_CAP = 25
_LOADING_TRACK_TICK_MS = 100
_LOADING_TRACK_STALE_MS = 500

# Detects visible loading indicators and ships back a bounded, sanitized descriptor built inside the
# page (never raw class/id/text/attribute strings), or null when nothing visible counts as loading (false when
# that is only because matches were skipped). Truthiness preserves the original bare-bool loading semantics
# exactly: null or false -> not loading, descriptor -> loading.
LOADING_INDICATOR_PROBE_JS = f"""
(budgetMs) => {{
    const selectors = [
        '[class*="spinner"]',
        '[class*="loading"]',
        '[class*="loader"]',
        '[class*="skeleton"]',
        '[class*="progress"]',
        '[class*="shimmer"]',
        '[role="progressbar"]',
        '[role="status"][aria-busy="true"]',
        '[aria-busy="true"]',
        '[aria-live="polite"][aria-busy="true"]',
        '.loading-overlay',
        '.page-loading',
        '.content-loading',
        'svg[class*="spin"]',
        'svg[class*="loading"]',
    ];

    const isVisible = (el) => {{
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return (
            style.display !== 'none' &&
            style.visibility !== 'hidden' &&
            style.opacity !== '0' &&
            rect.width > 0 &&
            rect.height > 0
        );
    }};

    const isAnimated = (el) => {{
        try {{
            if (typeof el.getAnimations === 'function') {{
                if (el.getAnimations({{ subtree: true }}).some(a => a.playState === 'running')) {{
                    return true;
                }}
            }}
        }} catch (e) {{
            // getAnimations can be unavailable or throw in some engines; fall through safely.
        }}
        try {{
            const name = window.getComputedStyle(el).animationName;
            return name !== 'none' && name !== '';
        }} catch (e) {{
            return false;
        }}
    }};

    const quantize = (rect) => {{
        const q = (v) => Math.max(0, Math.min(19, Math.floor(v / 100)));
        return [q(rect.left), q(rect.top), q(rect.width), q(rect.height)];
    }};

    // The broad `[class*="spinner"]` selector (index 0) also matches static <a> links whose class merely
    // contains "spinner"; treat such an anchor as a non-match unless it is animating or explicitly busy/
    // status/progressbar/determinate, so it neither blocks readiness nor enters the telemetry count.
    const isInertAnchorSpinner = (el) => {{
        try {{
            if ((el.tagName || '').toLowerCase() !== 'a') return false;
            if (isAnimated(el)) return false;
            if (el.getAttribute('aria-busy') === 'true') return false;
            const role = el.getAttribute('role');
            if (role === 'status' || role === 'progressbar') return false;
            const valuenow = el.getAttribute('aria-valuenow');
            if (valuenow !== null && valuenow !== '' && !isNaN(Number(valuenow))) return false;
            return true;
        }} catch (e) {{
            return false;
        }}
    }};

    // A match that has stayed up for a whole wait budget stops counting as loading until it goes away. A page timer
    // drops tracked matches that stop counting, and if it has not ticked recently every match starts over.
    let tracked = null;
    let now = 0;
    try {{
        if (budgetMs) {{
            now = performance.now();
            if (!(window.__skyvern_loading_tracked instanceof Map)) {{
                window.__skyvern_loading_tracked = new Map();
            }}
            const held = window.__skyvern_loading_tracked;
            if (held instanceof Map) {{
                if (!held.timer || now - held.ticked > {_LOADING_TRACK_STALE_MS}) {{
                    clearInterval(held.timer);
                    held.timer = null;
                    held.clear();
                }}
                tracked = held;
            }}
        }}
    }} catch (e) {{
        tracked = null;
    }}

    let first = null;
    let count = 0;
    let skipped = false;
    for (let sel = 0; sel < selectors.length; sel++) {{
        try {{
            const elements = document.querySelectorAll(selectors[sel]);
            for (const el of elements) {{
                if (!isVisible(el)) continue;
                if (sel === 0 && isInertAnchorSpinner(el)) continue;
                if (tracked) {{
                    try {{
                        const since = tracked.get(el);
                        if (since === undefined) {{
                            if (tracked.size < {_LOADING_MATCH_COUNT_CAP}) tracked.set(el, now);
                        }} else if (now - since >= budgetMs) {{
                            skipped = true;
                            continue;
                        }}
                    }} catch (e) {{
                        tracked = null;
                    }}
                }}
                count++;
                if (first === null) {{
                    try {{
                        const rect = el.getBoundingClientRect();
                        let determinate = null;
                        let progress = null;
                        const valuenow = el.getAttribute('aria-valuenow');
                        if (valuenow !== null && valuenow !== '' && !isNaN(Number(valuenow))) {{
                            determinate = true;
                            const valuemax = Number(el.getAttribute('aria-valuemax')) || 100;
                            const denom = valuemax || 100;
                            progress = Math.max(0, Math.min(10, Math.round((Number(valuenow) / denom) * 10)));
                        }} else if (el.getAttribute('role') === 'progressbar') {{
                            determinate = false;
                        }}
                        first = {{
                            sel: sel,
                            tag: (el.tagName || '').toLowerCase(),
                            animated: isAnimated(el),
                            determinate: determinate,
                            progress: progress,
                            ident: quantize(rect),
                        }};
                    }} catch (e) {{
                        first = {{ sel: sel, tag: null, animated: null, determinate: null, progress: null, ident: null }};
                    }}
                }}
                if (count >= {_LOADING_MATCH_COUNT_CAP}) break;
            }}
        }} catch (e) {{
            continue;
        }}
        if (count >= {_LOADING_MATCH_COUNT_CAP}) break;
    }}

    try {{
        if (tracked && tracked.size > 0 && !tracked.timer) {{
            const otherSelectors = selectors.slice(1).join(',');
            const stillCounts = (el) =>
                el.isConnected &&
                isVisible(el) &&
                (el.matches(otherSelectors) || (el.matches(selectors[0]) && !isInertAnchorSpinner(el)));
            tracked.ticked = now;
            tracked.timer = setInterval(() => {{
                try {{
                    const tick = performance.now();
                    if (tick - tracked.ticked > {_LOADING_TRACK_STALE_MS}) tracked.clear();
                    for (const el of tracked.keys()) {{
                        if (!stillCounts(el)) tracked.delete(el);
                    }}
                    tracked.ticked = tick;
                }} catch (e) {{
                    tracked.clear();
                }}
                if (tracked.size === 0) {{
                    clearInterval(tracked.timer);
                    tracked.timer = null;
                }}
            }}, {_LOADING_TRACK_TICK_MS});
        }}
    }} catch (e) {{
        // With no timer running, the next check starts every match over.
    }}

    if (first === null) {{
        return skipped ? false : null;
    }}
    first.n = Math.min(count, {_LOADING_MATCH_COUNT_CAP});
    return first;
}}
"""


@dataclasses.dataclass
class LoadingIndicatorObservation:
    """Caller-owned, O(1) state accumulated across the polls of a single loading-indicator wait.

    Only the first and last sanitized descriptors are retained; there is no per-poll list and no state
    that outlives the wait, so nothing bleeds across waits or runs.
    """

    detected: bool = False
    skipped: bool = False
    poll_count: int = 0
    first: Any | None = None
    last: Any | None = None
    descriptor_changes: int = 0
    stable_across_polls: bool = True


def _descriptor_identity(descriptor: Any) -> tuple:
    if not isinstance(descriptor, dict):
        return ("__non_dict__",)
    ident = descriptor.get("ident")
    ident_key = tuple(ident) if isinstance(ident, list) else None
    return (descriptor.get("sel"), descriptor.get("tag"), ident_key, descriptor.get("progress"))


def _record_loading_observation(observation: LoadingIndicatorObservation, descriptor: Any) -> None:
    observation.detected = True
    if observation.first is None:
        observation.first = descriptor
    elif _descriptor_identity(descriptor) != _descriptor_identity(observation.last):
        observation.stable_across_polls = False
        if observation.descriptor_changes < _LOADING_DESCRIPTOR_CHANGE_CAP:
            observation.descriptor_changes += 1
    observation.last = descriptor


def _bounded_int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(low, min(high, value))


def _match_count_bucket(value: Any) -> str:
    count = value if isinstance(value, int) and not isinstance(value, bool) else 1
    if count <= 1:
        return "1"
    if count <= 5:
        return "2-5"
    return "6+"


def _loading_indicator_span_fields(observation: LoadingIndicatorObservation) -> dict[str, Any]:
    """Pure sanitizer: allowlists both keys and values so a descriptor with hostile/extra fields
    contributes nothing beyond the fixed, bounded, low-cardinality attribute set."""
    fields: dict[str, Any] = {
        "loading_indicator.detected": bool(observation.detected),
        "loading_indicator.skipped": bool(observation.skipped),
        "loading_indicator.poll_count": min(max(observation.poll_count, 0), _LOADING_POLL_COUNT_CAP),
    }
    if not observation.detected:
        return fields

    last = observation.last if isinstance(observation.last, dict) else {}
    first = observation.first if isinstance(observation.first, dict) else {}

    sel = last.get("sel")
    if isinstance(sel, bool) or not isinstance(sel, int) or not (0 <= sel < len(_LOADING_INDICATOR_SELECTOR_LABELS)):
        fields["loading_indicator.selector"] = "unknown"
    else:
        fields["loading_indicator.selector"] = _LOADING_INDICATOR_SELECTOR_LABELS[sel]

    tag = last.get("tag")
    fields["loading_indicator.tag"] = tag if isinstance(tag, str) and tag in _STANDARD_HTML_TAGS else "custom"

    fields["loading_indicator.match_count_bucket"] = _match_count_bucket(last.get("n"))
    fields["loading_indicator.animated"] = bool(last.get("animated"))

    determinate = last.get("determinate")
    if determinate is True:
        fields["loading_indicator.determinate"] = "true"
    elif determinate is False:
        fields["loading_indicator.determinate"] = "false"
    else:
        fields["loading_indicator.determinate"] = "n/a"

    progress_first = _bounded_int(first.get("progress"), 0, 10)
    if progress_first is not None:
        fields["loading_indicator.progress_first"] = progress_first
    progress_last = _bounded_int(last.get("progress"), 0, 10)
    if progress_last is not None:
        fields["loading_indicator.progress_last"] = progress_last

    fields["loading_indicator.stable_across_polls"] = bool(observation.stable_across_polls)
    fields["loading_indicator.descriptor_changes"] = min(
        max(observation.descriptor_changes, 0), _LOADING_DESCRIPTOR_CHANGE_CAP
    )
    return fields


def _is_json_inlinable(arg: Any) -> bool:
    # ElementHandle / JSHandle aren't JSON-serialisable; those must keep
    # Playwright's own marshalling instead of being inlined into Runtime.evaluate.
    try:
        json.dumps(arg)
    except (TypeError, ValueError):
        return False
    return True


async def _dispatch_evaluate(frame: Page | Frame, expression: str, arg: Any | None, *, force_cdp: bool = False) -> Any:
    # force_cdp callers require the CDP main-world path regardless of prefix, so
    # short-circuit before the page/frame/JSON heuristics below. That path
    # dereferences page-only APIs (``page.context``); a Frame here is a caller
    # contract violation, so reject it explicitly instead of failing with an
    # incidental AttributeError deep inside the main-world hook.
    if force_cdp:
        if not is_page_like(frame):
            raise TypeError("force_cdp evaluation requires a top-level Page, not a Frame")
        return await evaluate_in_main_world(frame, expression, arg, force_cdp=True)
    # Page + prefix + JSON-safe arg → main-world hook (preserves the marker).
    # Iframe Frames and non-JSON args fall back to per-frame evaluate so iframe
    # contexts and Playwright handle-marshalling keep working.
    if not is_page_like(frame):
        return await frame.evaluate(expression=expression, arg=arg)
    context = frame.context
    # A page whose context is None (an engine's pre-attach/edge state) can't key
    # the prefix WeakKeyDictionary — get_main_world_prefix(None) would raise
    # instead of returning the no-prefix fallback, so take direct evaluate here.
    if context is None or get_main_world_prefix(context) is None:
        return await frame.evaluate(expression=expression, arg=arg)
    if arg is not None and not _is_json_inlinable(arg):
        return await frame.evaluate(expression=expression, arg=arg)
    return await evaluate_in_main_world(frame, expression, arg)


async def _dispatch_dom_utils_bootstrap(
    frame: Page | Frame, operation_arg: Any | None, *, force_cdp: bool = False
) -> Any:
    """Install helpers through the same world-selection route as the guarded operation."""
    if force_cdp:
        return await _dispatch_evaluate(frame, JS_FUNCTION_DEFS, None, force_cdp=True)
    if not is_page_like(frame):
        return await frame.evaluate(expression=JS_FUNCTION_DEFS, arg=None)
    context = frame.context
    if context is None or get_main_world_prefix(context) is None:
        return await frame.evaluate(expression=JS_FUNCTION_DEFS, arg=None)
    if operation_arg is not None and not _is_json_inlinable(operation_arg):
        return await frame.evaluate(expression=JS_FUNCTION_DEFS, arg=None)
    return await evaluate_in_main_world(frame, JS_FUNCTION_DEFS)


async def _wait_for_navigation_settle(
    frame: Page | Frame,
    timeout_ms: float,
    engine_selection: BrowserEngineSelection | None = None,
) -> None:
    if timeout_ms <= 0:
        return
    try:
        await frame.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception as e:
        if not _is_engine_error(e, engine_selection):
            raise
        return


async def _wait_for_screenshot_load_state(
    page: Page,
    timeout_ms: float,
    engine_selection: BrowserEngineSelection | None = None,
) -> None:
    # Unfinished load-blocking resources can delay 'load'; background fetches, WebSockets and
    # spinners do not inherently block it. Keep this guard non-fatal with its own timeout budget.
    if timeout_ms <= 0:
        return
    try:
        await page.wait_for_load_state("load", timeout=timeout_ms)
    except Exception as exc:
        if not _is_engine_error(exc, engine_selection):
            raise
        LOG.warning("Page did not reach load before screenshot; capturing current state anyway")


def _is_screenshot_target_closed(
    error: BaseException,
    engine_selection: BrowserEngineSelection | None = None,
) -> bool:
    if engine_selection is not None:
        error_message = str(error).lower()
        if "crash" in error_message:
            return False
        if isinstance(engine_selection.classify_error(error), BrowserTargetClosedError) and any(
            message in error_message for message in _SELECTED_SCREENSHOT_TARGET_CLOSED_MESSAGES
        ):
            return True
        # A bound stock-Playwright selection surfaces its canonical target-close as a base Error, not the
        # rich TargetClosedError family, so classify_error returns BrowserAutomationError above. Fall back to
        # the single canonical message only — never a broad substring — so renderer crashes stay generic.
        return _is_engine_error(error, engine_selection) and _SCREENSHOT_TARGET_CLOSED_MESSAGE.lower() in error_message
    return _is_engine_error(error, engine_selection) and _SCREENSHOT_TARGET_CLOSED_MESSAGE in str(error)


def _is_screenshot_no_drawn_area(error: BaseException) -> bool:
    """Chromium refuses to capture a viewport that has collapsed to zero in either axis. A reused
    remote CDP context left at 0x0 is the usual source; see _apply_viewport_on_reused_context."""
    with contextlib.suppress(Exception):
        return "cannot take screenshot with 0 " in str(error).lower()
    return False


def screenshot_failure_outcome(
    exc: BaseException, engine_selection: BrowserEngineSelection | None
) -> ScreenshotFailureOutcome:
    failure = exc.__cause__ if isinstance(exc, FailedToTakeScreenshot) and exc.__cause__ else exc
    # The checks read str(error), which an arbitrary exception can make raise.
    with contextlib.suppress(Exception):
        if isinstance(exc, ScreenshotTargetClosed) or _is_screenshot_target_closed(failure, engine_selection):
            return "target_closed"
        if isinstance(failure, (TimeoutError, ActionDeadlineExceeded)) or is_engine_timeout(failure, engine_selection):
            return "timeout"
    return "other_error"


def _load_cursor_overlay_js() -> str:
    path = f"{SKYVERN_DIR}/webeye/scraper/cursorOverlay.js"
    with open(path, encoding="utf-8") as f:
        return f.read()


_CURSOR_OVERLAY_JS = _load_cursor_overlay_js()


class ScreenshotMode(StrEnum):
    LITE = "lite"
    DETAILED = "detailed"


class ScreenshotPrimitive(StrEnum):
    PLAYWRIGHT = "playwright"
    CDP_RESCUE = "cdp_rescue"


class ScreenshotStage(StrEnum):
    ATTACH = "attach"
    GEOMETRY = "geometry"
    CAPTURE = "capture"
    VALIDATION = "validation"
    DETACH = "detach"
    TERMINAL = "terminal"
    UNKNOWN = "unknown"


class ScreenshotOutcome(StrEnum):
    SUCCESS = "success"
    TIMEOUT = "timeout"
    TARGET_CLOSED = "target_closed"
    DECLINED = "declined"
    SKIPPED = "skipped"
    ERROR = "error"


class ScreenshotEligibility(StrEnum):
    ELIGIBLE = "eligible"
    INELIGIBLE_FULL_PAGE = "ineligible_full_page"
    INELIGIBLE_ENGINE = "ineligible_engine"
    INELIGIBLE_BROWSER = "ineligible_browser"


def _screenshot_observation_fields(
    *,
    primitive: ScreenshotPrimitive,
    stage: ScreenshotStage,
    outcome: ScreenshotOutcome,
    elapsed_ms: float | None = None,
    timeout_budget_ms: float | None = None,
    primary_budget_ms: float | None = None,
    eligibility: ScreenshotEligibility | None = None,
) -> dict[str, Any]:
    """Fixed, bounded, low-cardinality screenshot telemetry for Datadog aggregation.

    Enum-typed keys keep cardinality bounded; numeric measures are clamped non-negative and integral.
    No page-derived token crosses this boundary.
    """
    fields: dict[str, Any] = {
        # Kept as a constant so existing log queries keyed on this field keep matching.
        "screenshot.arm": "control",
        "screenshot.primitive": primitive.value,
        "screenshot.stage": stage.value,
        "screenshot.outcome": outcome.value,
    }
    if elapsed_ms is not None:
        fields["screenshot.elapsed_ms"] = max(0, int(elapsed_ms))
    if timeout_budget_ms is not None:
        fields["screenshot.timeout_budget_ms"] = max(0, int(timeout_budget_ms))
    if primary_budget_ms is not None:
        fields["screenshot.primary_budget_ms"] = max(0, int(primary_budget_ms))
    if eligibility is not None:
        fields["screenshot.eligibility"] = eligibility.value
    return fields


def _cdp_rescue_eligibility(
    *,
    full_page: bool,
    engine_selection: BrowserEngineSelection | None,
    page: Page,
) -> ScreenshotEligibility:
    """Classify whether a timed-out capture may be rescued over raw CDP."""
    if full_page:
        return ScreenshotEligibility.INELIGIBLE_FULL_PAGE
    if engine_selection is not None and engine_selection.name == SKYCDP_ENGINE_NAME:
        return ScreenshotEligibility.INELIGIBLE_ENGINE
    if page.context is None:
        return ScreenshotEligibility.INELIGIBLE_BROWSER
    # launch_persistent_context (the stealth-Chromium fleet) exposes no owning Browser, so
    # context.browser is None; CDP still attaches through context.new_cdp_session. Only exclude a
    # Browser that is present and explicitly non-Chromium.
    browser = page.context.browser
    if browser is not None and browser.browser_type.name != "chromium":
        return ScreenshotEligibility.INELIGIBLE_BROWSER
    return ScreenshotEligibility.ELIGIBLE


_PRIMARY_CAPTURE_SHARE = 0.75


@dataclasses.dataclass
class _CaptureDeadline:
    """One capture's deadline in loop time, shared by its viewports so the Playwright leg leaves the rescue a tail."""

    at: float
    animations: Literal["allow", "disabled"] = "disabled"
    caret: Literal["hide", "initial"] = "hide"
    record_health: bool = True
    primary_stalled: bool = False
    on_unanswered: Callable[[UnansweredRawCapture], None] | None = None

    def remaining_ms(self) -> int:
        # Never 0: Playwright reads a zero timeout as no timeout at all.
        return max(1, int((self.at - asyncio.get_running_loop().time()) * 1000))

    def primary_budget_ms(self) -> int:
        return max(1, int(self.remaining_ms() * _PRIMARY_CAPTURE_SHARE))


def _records_health(capture: _CaptureDeadline | None) -> bool:
    return capture is None or capture.record_health


async def _restore_invalid_viewport_before_screenshot(page: Page) -> None:
    viewport = page.viewport_size
    if not isinstance(viewport, dict):
        return

    width = viewport.get("width")
    height = viewport.get("height")
    if not (isinstance(width, int) and isinstance(height, int)) or (width > 0 and height > 0):
        return

    settings = SettingsManager.get_settings()
    restored_viewport = {
        "width": width if width > 0 else settings.BROWSER_WIDTH,
        "height": height if height > 0 else settings.BROWSER_HEIGHT,
    }
    if restored_viewport["width"] <= 0 or restored_viewport["height"] <= 0:
        return

    LOG.warning(
        "Restoring invalid page viewport before screenshot",
        viewport=viewport,
        restored_viewport=restored_viewport,
    )
    await page.set_viewport_size(restored_viewport)


async def _cover_values_before_picture(page: Page) -> None:
    # Imported here because that module imports this one.
    from skyvern.webeye.redacted_screen_mask import cover_before_picture

    await cover_before_picture(page)


async def _page_screenshot_helper(
    page: Page,
    file_path: str | None = None,
    full_page: bool = False,
    timeout: float = SettingsManager.get_settings().BROWSER_SCREENSHOT_TIMEOUT_MS,
    engine_selection: BrowserEngineSelection | None = None,
    capture: _CaptureDeadline | None = None,
) -> bytes:
    # A health-silent capture runs between the user's own statements, so it must not resize the page or evaluate
    # the cursor overlay toggles, which also tally EVALUATE strikes.
    if _records_health(capture):
        await _restore_invalid_viewport_before_screenshot(page)
    toggle_cursor = SettingsManager.get_settings().BROWSER_CURSOR_VISUALIZATION and _records_health(capture)
    if toggle_cursor:
        try:
            await SkyvernFrame.hide_cursor_overlay(page)
        except Exception:
            pass
    try:
        await _cover_values_before_picture(page)
        return await _control_screenshot(
            page=page,
            file_path=file_path,
            full_page=full_page,
            timeout=timeout,
            engine_selection=engine_selection,
            capture=capture,
        )
    finally:
        if toggle_cursor:
            try:
                await SkyvernFrame.show_cursor_overlay(page)
            except Exception:
                pass


async def _bounded_page_screenshot(
    page: Page,
    file_path: str | None,
    full_page: bool,
    timeout: float,
    animations: Literal["allow", "disabled"],
    caret: Literal["hide", "initial"],
) -> bytes:
    options: dict[str, Any] = {"animations": animations}
    if caret != "hide":
        options["caret"] = caret
    # The driver's own screenshot timeout has been seen not to fire for hours on an unresponsive page. The
    # action deadline also re-cancels a driver that swallows the first cancellation and rejects a late image.
    async with under_action_deadline(budget_ms=int(timeout)):
        screenshot = await cancellable_driver_call(
            lambda: page.screenshot(path=file_path, timeout=timeout, full_page=full_page, **options)
        )
    return screenshot


async def _control_screenshot(
    page: Page,
    file_path: str | None,
    full_page: bool,
    timeout: float,
    engine_selection: BrowserEngineSelection | None,
    capture: _CaptureDeadline | None = None,
) -> bytes:
    """Playwright-first, raw-CDP rescue on timeout for the eligible path; a stalled or health-silent eligible
    capture starts on raw CDP instead."""
    record_health = _records_health(capture)
    caret: Literal["hide", "initial"] = capture.caret if capture is not None else "hide"
    # Only a rescuable capture gives up part of its budget to leave the rescue a tail.
    split_capture = (
        capture
        if capture is not None
        and _cdp_rescue_eligibility(full_page=full_page, engine_selection=engine_selection, page=page)
        == ScreenshotEligibility.ELIGIBLE
        else None
    )
    # On a slow-compositing page a raw capture needs most of the deadline, which the rescue's tail never leaves it.
    if split_capture is not None and (split_capture.primary_stalled or not record_health):
        rescued = await _cdp_rescue_screenshot(
            page=page, file_path=file_path, engine_selection=engine_selection, capture=split_capture
        )
        if isinstance(rescued, bytes):
            if record_health:
                skyvern_context.record_browser_recovery(BrowserOperation.SCREENSHOT)
            return rescued
        if not record_health:
            # Playwright is slower than the raw capture, so it only follows a raw attempt that ended early.
            if isinstance(rescued, _RescueTimedOut):
                raise ActionDeadlineExceeded("The raw CDP screenshot timed out")
            return await _bounded_page_screenshot(
                page, file_path, full_page, split_capture.remaining_ms(), split_capture.animations, caret
            )
    primary_timeout = split_capture.primary_budget_ms() if split_capture is not None else timeout
    try:
        return await _bounded_page_screenshot(
            page, file_path, full_page, primary_timeout, capture.animations if capture else "disabled", caret
        )
    except Exception as timeout_error:
        # A driver that left its own timeout unanswered would leave the rescue and the retry, which go
        # through it too, unanswered as well.
        if isinstance(timeout_error, ActionDeadlineExceeded) or not is_engine_timeout(timeout_error, engine_selection):
            raise
        if page.is_closed():
            raise
        eligibility = _cdp_rescue_eligibility(full_page=full_page, engine_selection=engine_selection, page=page)
        LOG.info(
            "Screenshot playwright attempt timed out; evaluating raw CDP rescue eligibility",
            **_screenshot_observation_fields(
                primitive=ScreenshotPrimitive.PLAYWRIGHT,
                stage=ScreenshotStage.CAPTURE,
                outcome=ScreenshotOutcome.TIMEOUT,
                timeout_budget_ms=timeout,
                primary_budget_ms=primary_timeout,
                eligibility=eligibility,
            ),
        )
        if eligibility == ScreenshotEligibility.ELIGIBLE:
            # A failed rescue ends this attempt; scaled viewports retain the animation retry.
            rescued = await _cdp_rescue_screenshot(
                page=page, file_path=file_path, engine_selection=engine_selection, capture=split_capture
            )
            if page.is_closed():
                raise
            if isinstance(rescued, bytes):
                LOG.info("Recovered the screenshot over raw CDP after the page screenshot failed", file_path=file_path)
                if record_health:
                    skyvern_context.record_browser_recovery(BrowserOperation.SCREENSHOT)
                if split_capture is not None:
                    split_capture.primary_stalled = True
                return rescued
            if not isinstance(rescued, _RescueDeclined):
                raise
        # An unsplit retry of a capture that already allowed animations repeats the first attempt on a fresh full
        # timeout. A split retry only gets what is left of the deadline, and the page may have finished loading.
        if split_capture is None and capture is not None and capture.animations == "allow":
            raise
        LOG.info(
            f"Timeout error while taking screenshot: {str(timeout_error)}. Going to take a screenshot again with animation allowed."
        )
        # No rescue follows the retry, so it gets the whole remaining window.
        retry_timeout = split_capture.remaining_ms() if split_capture is not None else timeout
        return await _bounded_page_screenshot(page, file_path, full_page, retry_timeout, "allow", caret)


_monotonic = time.monotonic  # test seam: monkeypatch page_module._monotonic, never the time module


class CaptureHookFailed(Exception):
    """A capture's ``before_capture`` or ``after_capture`` hook raised, so the capture fails instead of falling back."""


async def _run_capture_hook(hook: Callable[[], Awaitable[None]] | None) -> None:
    if hook is None:
        return
    try:
        await hook()
    except Exception as exc:
        raise CaptureHookFailed(str(exc) or type(exc).__name__) from exc


async def _current_viewpoint_screenshot_helper(
    page: Page,
    file_path: str | None = None,
    full_page: bool = False,
    timeout: float = SettingsManager.get_settings().BROWSER_SCREENSHOT_TIMEOUT_MS,
    mode: ScreenshotMode = ScreenshotMode.DETAILED,
    engine_selection: BrowserEngineSelection | None = None,
    capture: _CaptureDeadline | None = None,
    before_capture: Callable[[], Awaitable[None]] | None = None,
    after_capture: Callable[[], Awaitable[None]] | None = None,
) -> bytes:
    if page.is_closed():
        LOG.info(
            "Skipping screenshot because target is closed",
            full_page=full_page,
            mode=mode.value if hasattr(mode, "value") else str(mode),
        )
        raise ScreenshotTargetClosed(error_message="Page is closed")
    await _run_capture_hook(before_capture)

    # Capture page context for debugging screenshot issues
    url = redact_url_secrets(page.url)
    try:
        viewport = page.viewport_size
        viewport_info = f"{viewport['width']}x{viewport['height']}" if viewport else "unknown"
    except Exception:
        viewport_info = "unknown"

    terminal_primitive = ScreenshotPrimitive.PLAYWRIGHT
    capture_start = time.time()
    try:
        if mode == ScreenshotMode.DETAILED:
            await _wait_for_screenshot_load_state(
                page,
                timeout_ms=SettingsManager.get_settings().BROWSER_SCREENSHOT_LOAD_STATE_TIMEOUT_MS,
                engine_selection=engine_selection,
            )
        start_time = time.time()
        screenshot = await _page_screenshot_helper(
            page=page,
            file_path=file_path or None,
            full_page=full_page,
            timeout=timeout,
            engine_selection=engine_selection,
            capture=capture,
        )
        end_time = time.time()
        LOG.debug(
            "Screenshot taking time",
            screenshot_time=end_time - start_time,
            file_path=file_path,
            **_screenshot_observation_fields(
                primitive=terminal_primitive,
                stage=ScreenshotStage.TERMINAL,
                outcome=ScreenshotOutcome.SUCCESS,
                elapsed_ms=(end_time - capture_start) * 1000,
                timeout_budget_ms=timeout,
            ),
        )
        if _records_health(capture):
            skyvern_context.record_browser_success()
    except Exception as e:
        # ActionDeadlineExceeded is our own canonical signal, not a driver error, so a pinned engine's
        # is_engine_error rejects it; exempt it here so it reaches the established terminal mapper (timeout)
        # instead of being re-raised untelemetered.
        if (
            engine_selection is not None
            and not isinstance(e, ActionDeadlineExceeded)
            and not _is_engine_error(e, engine_selection)
        ):
            raise
        terminal_elapsed_ms = (time.time() - capture_start) * 1000
        if page.is_closed() or _is_screenshot_target_closed(e, engine_selection):
            LOG.info(
                "Skipping screenshot because target closed during capture",
                url=url,
                viewport=viewport_info,
                full_page=full_page,
                mode=mode.value if hasattr(mode, "value") else str(mode),
                **_screenshot_observation_fields(
                    primitive=terminal_primitive,
                    stage=ScreenshotStage.TERMINAL,
                    outcome=ScreenshotOutcome.TARGET_CLOSED,
                    elapsed_ms=terminal_elapsed_ms,
                    timeout_budget_ms=timeout,
                ),
            )
            raise ScreenshotTargetClosed(error_message=str(e)) from e
        record_health = _records_health(capture)
        timeout_log = LOG.warning if record_health else LOG.info
        failure_log = LOG.error if record_health else LOG.info
        if isinstance(e, ActionDeadlineExceeded) or is_engine_timeout(e, engine_selection):
            if record_health:
                skyvern_context.record_browser_timeout(BrowserOperation.SCREENSHOT)
            timeout_log(
                "Screenshot timeout",
                timeout_ms=timeout,
                url=url,
                viewport=viewport_info,
                full_page=full_page,
                mode=mode.value if hasattr(mode, "value") else str(mode),
                screenshot_stage=_extract_playwright_screenshot_stage(e),
                error=str(e),
                **_screenshot_observation_fields(
                    primitive=terminal_primitive,
                    stage=ScreenshotStage.TERMINAL,
                    outcome=ScreenshotOutcome.TIMEOUT,
                    elapsed_ms=terminal_elapsed_ms,
                    timeout_budget_ms=timeout,
                ),
            )
            raise FailedToTakeScreenshot(error_message=str(e)) from e
        failure_log(
            "Screenshot failed",
            url=url,
            viewport=viewport_info,
            full_page=full_page,
            error=str(e),
            exc_info=True,
            **_screenshot_observation_fields(
                primitive=terminal_primitive,
                stage=ScreenshotStage.TERMINAL,
                outcome=ScreenshotOutcome.ERROR,
                elapsed_ms=terminal_elapsed_ms,
                timeout_budget_ms=timeout,
            ),
        )
        if _is_screenshot_no_drawn_area(e):
            raise ScreenshotPageHasNoDrawnArea(error_message=str(e)) from e
        raise FailedToTakeScreenshot(error_message=str(e)) from e
    else:
        await _run_capture_hook(after_capture)
        return screenshot


CDP_RESCUE_SESSION_TIMEOUT_SECONDS = 5
CDP_RESCUE_CAPTURE_TIMEOUT_SECONDS = 5
CDP_RESCUE_DETACH_TIMEOUT_SECONDS = 2
_CDP_RESCUE_MIN_WORK_SECONDS = 0.1
# Until geometry answers, a raw-first capture reserves the measured 210-412ms detach; detach later gets what is left.
_CDP_RESCUE_RAW_FIRST_DETACH_RESERVE_SECONDS = 0.5
# After geometry it reserves only decode/validate plus detach of a completed capture: at most 44ms and 2ms on local
# Chromium at 6400x3600.
_CDP_RESCUE_RAW_FIRST_SUCCESS_RESERVE_SECONDS = 0.1
# Left after the rescue's detach so the caller's terminal mapping still runs inside the capture deadline.
_CDP_RESCUE_DEADLINE_MARGIN_SECONDS = 0.1
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"


def ensure_png_bytes(data: bytes) -> bytes:
    if data.startswith(_PNG_SIGNATURE):
        return data
    with Image.open(BytesIO(data), formats=("JPEG",)) as image:
        buffer = BytesIO()
        image.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


class _RescueDeclined:
    """Scaled viewport requiring the existing Playwright animation retry."""


_RESCUE_DECLINED = _RescueDeclined()


class _RescueTimedOut:
    """A rescue stage ran out of its time."""


_RESCUE_TIMED_OUT = _RescueTimedOut()


_T = TypeVar("_T")


async def _wait_out(task: asyncio.Future[_T]) -> bool:
    """Wait for ``task`` without cancelling it and retrieve its outcome; returns whether the waiter was cancelled."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            cancelled = True
    if not task.cancelled():
        task.exception()
    return cancelled


async def _detach_rescue_session(
    session: CDPSession,
    *,
    page: Page,
    engine_selection: BrowserEngineSelection | None,
    timeout: float,
    record_health: bool,
) -> None:
    """Detach on its own bound, since cancelling it sooner would leave a wedged session open browser-side. A cancelled
    health-silent caller waits it out through repeated cancellation; any other caller drains it once."""
    failure_log = LOG.warning if record_health else LOG.info

    async def detach_with_observation() -> None:
        detach_start = time.time()
        try:
            await asyncio.wait_for(session.detach(), timeout=timeout)
        except Exception as exc:
            # Same precedence as the capture/rescue classifier: a selected-engine target closure
            # is TARGET_CLOSED, else a builtin/selected-engine timeout is TIMEOUT, else ERROR.
            if _is_screenshot_target_closed(exc, engine_selection) or page.is_closed():
                detach_outcome = ScreenshotOutcome.TARGET_CLOSED
            elif isinstance(exc, TimeoutError) or is_engine_timeout(exc, engine_selection):
                detach_outcome = ScreenshotOutcome.TIMEOUT
            else:
                detach_outcome = ScreenshotOutcome.ERROR
            failure_log(
                "Raw CDP rescue screenshot detach failed",
                **_screenshot_observation_fields(
                    primitive=ScreenshotPrimitive.CDP_RESCUE,
                    stage=ScreenshotStage.DETACH,
                    outcome=detach_outcome,
                    elapsed_ms=(time.time() - detach_start) * 1000,
                    timeout_budget_ms=timeout * 1000,
                ),
            )
            raise

    detach_task = asyncio.create_task(detach_with_observation())
    if record_health:
        with contextlib.suppress(Exception):
            try:
                await asyncio.shield(detach_task)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await detach_task
                raise
        return
    if await _wait_out(detach_task):
        raise asyncio.CancelledError


@dataclasses.dataclass(eq=False)
class UnansweredRawCapture:
    """A health-silent raw capture the browser had not answered by its deadline, still attached on its CDP session."""

    request: asyncio.Task[dict[str, Any]]
    session: CDPSession
    page: Page
    engine_selection: BrowserEngineSelection | None
    released: bool = False

    def answered(self) -> bool:
        return self.request.done()

    async def release(self) -> None:
        """Drop the request and its late frame, then detach the session; a cancelled caller still detaches first."""
        if self.released:
            return
        self.released = True
        self.request.cancel()
        cancelled = await _wait_out(self.request)
        await _detach_rescue_session(
            self.session,
            page=self.page,
            engine_selection=self.engine_selection,
            timeout=_CDP_RESCUE_RAW_FIRST_DETACH_RESERVE_SECONDS,
            record_health=False,
        )
        if cancelled:
            raise asyncio.CancelledError


async def _cdp_rescue_screenshot(
    page: Page,
    file_path: str | None,
    *,
    engine_selection: BrowserEngineSelection | None = None,
    capture: _CaptureDeadline | None = None,
) -> bytes | _RescueDeclined | _RescueTimedOut | None:
    """Return image bytes, a scaled-viewport decline, a timeout, or None after another failed or skipped rescue. With
    a ``capture`` deadline, every stage including detach ends before it, and a window too short for work plus detach
    is skipped."""
    session = None
    stage = ScreenshotStage.ATTACH
    start = time.time()
    loop = asyncio.get_running_loop()
    detach_timeout: float = CDP_RESCUE_DETACH_TIMEOUT_SECONDS
    record_health = _records_health(capture)
    failure_log = LOG.warning if record_health else LOG.info
    work_end: float | None = None
    cleanup_end: float | None = None
    on_unanswered = capture.on_unanswered if capture is not None else None
    request: asyncio.Task[dict[str, Any]] | None = None

    def _fields(reached: ScreenshotStage, outcome: ScreenshotOutcome) -> dict[str, Any]:
        return _screenshot_observation_fields(
            primitive=ScreenshotPrimitive.CDP_RESCUE,
            stage=reached,
            outcome=outcome,
            elapsed_ms=(time.time() - start) * 1000,
        )

    def _stage_timeout(stage_seconds: float) -> float:
        return stage_seconds if work_end is None else max(0.0, min(stage_seconds, work_end - loop.time()))

    if capture is not None:
        cleanup_end = capture.at - _CDP_RESCUE_DEADLINE_MARGIN_SECONDS
        detach_timeout = min(detach_timeout, (cleanup_end - loop.time()) / 2)
        detach_reserve = (
            detach_timeout if record_health else min(detach_timeout, _CDP_RESCUE_RAW_FIRST_DETACH_RESERVE_SECONDS)
        )
        work_end = cleanup_end - detach_reserve
        if work_end - loop.time() < _CDP_RESCUE_MIN_WORK_SECONDS:
            LOG.info(
                "Raw CDP rescue screenshot skipped; the capture deadline leaves no room for it",
                **_fields(ScreenshotStage.ATTACH, ScreenshotOutcome.SKIPPED),
            )
            return None

    try:
        session = await asyncio.wait_for(
            page.context.new_cdp_session(page), timeout=_stage_timeout(CDP_RESCUE_SESSION_TIMEOUT_SECONDS)
        )
        stage = ScreenshotStage.GEOMETRY
        stage_start = loop.time()
        async with asyncio.timeout(_stage_timeout(CDP_RESCUE_CAPTURE_TIMEOUT_SECONDS)) as stage_deadline:
            # The renderer round-trip shares the capture budget and can still time out on a stuck renderer.
            geometry = await session.send(
                "Runtime.evaluate",
                {
                    "expression": "({deviceScaleFactor: window.devicePixelRatio, "
                    "viewportScale: window.visualViewport.scale})",
                    "returnByValue": True,
                },
            )
            if geometry["result"]["value"] != {"deviceScaleFactor": 1, "viewportScale": 1}:
                # A scaled CDP clip can reset Chromium's emulated DPR, so leave scaled captures to Playwright.
                LOG.info(
                    "Raw CDP rescue screenshot declined scaled viewport",
                    **_fields(ScreenshotStage.GEOMETRY, ScreenshotOutcome.DECLINED),
                )
                return _RESCUE_DECLINED
            stage = ScreenshotStage.CAPTURE
            current_deadline = stage_deadline.when()
            if not record_health and cleanup_end is not None and current_deadline is not None:
                stage_deadline.reschedule(
                    max(
                        current_deadline,
                        min(
                            stage_start + CDP_RESCUE_CAPTURE_TIMEOUT_SECONDS,
                            cleanup_end - _CDP_RESCUE_RAW_FIRST_SUCCESS_RESERVE_SECONDS,
                        ),
                    )
                )
            # Health-silent captures trade a larger PNG for a several-times-faster encode so a large viewport fits the
            # raw work window; agent-path captures keep the default encode.
            params: dict[str, str | bool] = {
                "format": "png",
                "captureBeyondViewport": False,
                **({} if record_health else {"optimizeForSpeed": True}),
            }
            if on_unanswered is None:
                result = await session.send("Page.captureScreenshot", params)
            else:
                # Shielded so a deadline leaves the request outstanding for the caller instead of abandoning it.
                request = asyncio.create_task(session.send("Page.captureScreenshot", params))
                result = await asyncio.shield(request)
        stage = ScreenshotStage.VALIDATION
        data = base64.b64decode(result.get("data", ""), validate=False)
        if not data.startswith((_PNG_SIGNATURE, _JPEG_SIGNATURE)):
            failure_log(
                "Raw CDP rescue screenshot returned an unrecognized image payload",
                payload_bytes=len(data),
                payload_prefix=data[:4].hex(),
                **_fields(ScreenshotStage.VALIDATION, ScreenshotOutcome.ERROR),
            )
            return None
        if file_path is not None:
            Path(file_path).parent.mkdir(parents=True, exist_ok=True)
            Path(file_path).write_bytes(data)
        LOG.info("Raw CDP rescue screenshot captured", **_fields(ScreenshotStage.VALIDATION, ScreenshotOutcome.SUCCESS))
        return data
    except Exception as exc:
        if _is_screenshot_target_closed(exc, engine_selection) or page.is_closed():
            outcome = ScreenshotOutcome.TARGET_CLOSED
        elif isinstance(exc, TimeoutError) or is_engine_timeout(exc, engine_selection):
            outcome = ScreenshotOutcome.TIMEOUT
        else:
            outcome = ScreenshotOutcome.ERROR
        failure_log(
            "Raw CDP rescue screenshot failed",
            exc_info=record_health,
            **_fields(stage, outcome),
        )
        if (
            on_unanswered is not None
            and request is not None
            and not request.done()
            and session is not None
            and stage == ScreenshotStage.CAPTURE
            and outcome == ScreenshotOutcome.TIMEOUT
        ):
            on_unanswered(
                UnansweredRawCapture(request=request, session=session, page=page, engine_selection=engine_selection)
            )
            request = None
            session = None
        return _RESCUE_TIMED_OUT if outcome == ScreenshotOutcome.TIMEOUT else None
    finally:
        cancelled = False
        if request is not None:
            request.cancel()
            cancelled = await _wait_out(request)
        if session is not None:
            if cleanup_end is not None:
                detach_timeout = max(0.0, min(detach_timeout, cleanup_end - loop.time()))
            await _detach_rescue_session(
                session,
                page=page,
                engine_selection=engine_selection,
                timeout=detach_timeout,
                record_health=record_health,
            )
        if cancelled:
            raise asyncio.CancelledError


async def take_element_screenshot(
    locator: Locator,
    timeout: float = SettingsManager.get_settings().BROWSER_SCREENSHOT_TIMEOUT_MS,
    engine_selection: BrowserEngineSelection | None = None,
) -> bytes:
    try:
        page = locator.page
    except AssertionError as e:
        raise FailedToTakeScreenshot(error_message="Page is unavailable") from e

    if page.is_closed():
        raise FailedToTakeScreenshot(error_message="Page is closed")
    await _cover_values_before_picture(page)
    try:
        return await locator.screenshot(timeout=timeout, animations="disabled")
    except Exception as error:
        if not _is_engine_error(error, engine_selection):
            raise
        if not is_engine_timeout(error, engine_selection):
            raise FailedToTakeScreenshot(error_message=str(error)) from error
        try:
            return await locator.screenshot(timeout=timeout, animations="allow")
        except Exception as retry_error:
            if not _is_engine_error(retry_error, engine_selection):
                raise
            raise FailedToTakeScreenshot(error_message=str(retry_error)) from retry_error


async def _scrolling_screenshots_helper(
    page: Page,
    url: str | None = None,
    draw_boxes: bool = False,
    max_number: int = SettingsManager.get_settings().MAX_NUM_SCREENSHOTS,
    mode: ScreenshotMode = ScreenshotMode.DETAILED,
    engine_selection: BrowserEngineSelection | None = None,
    partial_frames: list[tuple[bytes, int]] | None = None,
    capture: _CaptureDeadline | None = None,
    before_capture: Callable[[], Awaitable[None]] | None = None,
    after_capture: Callable[[], Awaitable[None]] | None = None,
) -> tuple[list[bytes], list[int]]:
    url = redact_url_secrets(url) if url else url
    # page is the main frame and the index must be 0
    skyvern_page = await SkyvernFrame.create_instance(frame=page, engine_selection=engine_selection)
    frame = "main.frame"
    frame_index = 0

    # DEPRECATED: visual bounding box overlays are no longer rendered during scraping.
    # ``draw_boxes`` is False by default for all scrape callers; the ``if draw_boxes:``
    # branches below are retained briefly for backwards compatibility and are
    # scheduled for removal. The LITE-mode override is kept as a defensive guard.
    if mode == ScreenshotMode.LITE:
        draw_boxes = False

    screenshots: list[bytes] = []
    positions: list[int] = []
    if await skyvern_page.is_window_scrollable():
        scroll_y_px_old = -30.0
        _, initial_scroll_height = await skyvern_page.get_scroll_width_and_height()
        scroll_y_px = await skyvern_page.scroll_to_top(draw_boxes=draw_boxes, frame=frame, frame_index=frame_index)
        # Checking max number of screenshots to prevent infinite loop
        # We are checking the difference between the old and new scroll_y_px to determine if we have reached the end of the
        # page. If the difference is less than 25, we assume we have reached the end of the page.
        while abs(scroll_y_px_old - scroll_y_px) > 25 and len(screenshots) < max_number:
            # check if the scroll height changed, if so, rebuild the element tree
            _, scroll_height = await skyvern_page.get_scroll_width_and_height()
            if scroll_height != initial_scroll_height:
                LOG.debug(
                    "Scroll height changed, rebuild the element tree",
                    scroll_height=scroll_height,
                    initial_scroll_height=initial_scroll_height,
                )
                await skyvern_page.build_tree_from_body(frame_name=frame, frame_index=frame_index)
                initial_scroll_height = scroll_height

            screenshot = await _current_viewpoint_screenshot_helper(
                page=page,
                mode=mode,
                engine_selection=engine_selection,
                capture=capture,
                before_capture=before_capture,
                after_capture=after_capture,
            )
            screenshots.append(screenshot)
            positions.append(int(scroll_y_px))
            if partial_frames is not None:
                partial_frames.append((screenshot, int(scroll_y_px)))
            scroll_y_px_old = scroll_y_px
            LOG.debug("Scrolling to next page", url=url, num_screenshots=len(screenshots))
            scroll_y_px = await skyvern_page.scroll_to_next_page(
                draw_boxes=draw_boxes,
                frame=frame,
                frame_index=frame_index,
                need_overlap=(mode == ScreenshotMode.DETAILED),
            )
            LOG.debug(
                "Scrolled to next page",
                scroll_y_px=scroll_y_px,
                scroll_y_px_old=scroll_y_px_old,
            )
        if draw_boxes:
            await skyvern_page.remove_bounding_boxes()
        await skyvern_page.scroll_to_top(draw_boxes=False, frame=frame, frame_index=frame_index)

        if mode == ScreenshotMode.DETAILED:
            # wait until animation ends, which is triggered by scrolling
            await skyvern_page.safe_wait_for_animation_end(caller="scrolling_screenshot")
    else:
        if draw_boxes:
            await skyvern_page.build_elements_and_draw_bounding_boxes(frame=frame, frame_index=frame_index)

        LOG.debug("Page is not scrollable", url=url, num_screenshots=len(screenshots))
        screenshot = await _current_viewpoint_screenshot_helper(
            page=page,
            mode=mode,
            engine_selection=engine_selection,
            capture=capture,
            before_capture=before_capture,
            after_capture=after_capture,
        )
        screenshots.append(screenshot)
        positions.append(0)

        if draw_boxes:
            await skyvern_page.remove_bounding_boxes()

    return screenshots, positions


def _merge_images_by_position(images: list[Image.Image], positions: list[int]) -> Image.Image:
    """Merge screenshots vertically using scroll positions to remove overlaps."""
    if not images:
        raise ValueError("no images to merge")
    if len(images) != len(positions):
        raise ValueError("images and positions length mismatch")

    if len(images) == 1:
        return images[0]

    max_width = max(img.width for img in images)

    merged_height = images[0].height
    for i in range(1, len(images)):
        merged_height += positions[i] - positions[i - 1]

    merged_img = Image.new("RGB", (max_width, merged_height), color=(255, 255, 255))
    merged_complete = False
    try:
        current_y = 0
        merged_img.paste(images[0], (0, current_y))
        current_y += images[0].height

        for i in range(1, len(images)):
            step = positions[i] - positions[i - 1]
            overlap = images[i].height - step
            if overlap > 0:
                cropped = images[i].crop((0, overlap, images[i].width, images[i].height))
            else:
                cropped = images[i]

            try:
                merged_img.paste(cropped, (0, current_y))
                current_y += cropped.height
            finally:
                # paste copies the pixels, so a freshly cropped temporary is dead here; close it to
                # release the decode eagerly, even if the paste raised. Aliases of ``images[i]`` (no
                # overlap) are left for the caller to close, since it still owns every input image.
                if cropped is not images[i]:
                    cropped.close()
        merged_complete = True
    finally:
        # On failure the caller never receives ``merged_img`` and cannot hand it to
        # ``_close_screenshot_stitch_resources``, so release the stitched canvas here before the
        # exception unwinds through the fallback/OOM path.
        if not merged_complete:
            merged_img.close()

    return merged_img


# The browser driver's per-call stack capture can leave caller frames (and the screenshot bytes they hold) in a
# reference cycle until a full collection. That collection pauses the whole event loop, so rate-limit it.
_last_stitch_gc_at = float("-inf")


def _collect_after_stitch() -> None:
    global _last_stitch_gc_at
    now = time.monotonic()
    if now - _last_stitch_gc_at < SettingsManager.get_settings().SCREENSHOT_STITCH_GC_MIN_INTERVAL_SECONDS:
        return
    _last_stitch_gc_at = now
    gc.collect()


def _stitch_screenshots_to_png(
    screenshots: list[bytes], positions: list[int], collect_due: list[bool] | None = None
) -> bytes:
    images: list[Image.Image] = []
    merged_img: Image.Image | None = None
    buffer: BytesIO | None = None
    try:
        for screenshot in screenshots:
            with Image.open(BytesIO(screenshot)) as img:
                img.load()
                images.append(img)

        merged_img = _merge_images_by_position(images, positions)

        buffer = BytesIO()
        merged_img.save(buffer, format="PNG")
        buffer.seek(0)
        return buffer.read()
    finally:
        _close_screenshot_stitch_resources(images, merged_img, buffer)
        if len(images) > 1:
            if collect_due is None:
                _collect_after_stitch()
            else:
                collect_due.append(True)


# One decoded stitch at a time per event loop, as when the stitch ran on the loop itself. Values are weak so a
# finished loop is not kept alive by its bound lock; every holder and waiter keeps its own strong reference.
_stitch_admission_locks: weakref.WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


# One process-owned worker runs every offloaded stitch, so the large decode/merge/encode allocations are not spread
# across the shared default pool's threads; retained RSS grew as more pool threads did stitching. Each loop's
# admission still allows at most one submitted stitch from that loop.
_STITCH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screenshot-stitch")


def _stitch_admission() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _stitch_admission_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _stitch_admission_locks[loop] = lock
    return lock


class _DeferredCancellation:
    """Cancellation absorbed while a submitted stitch finishes, re-delivered with the same count afterwards."""

    def __init__(self, task: asyncio.Task[Any]) -> None:
        self._task = task
        self._absorbed = 0
        self._undelivered = 0

    def absorb(self) -> None:
        self._task.uncancel()
        self._absorbed += 1

    def redeliver_soon(self) -> None:
        # Queued rather than immediate, so it lands at the next suspension like a cancel requested while the loop
        # was blocked; an immediate cancel would be claimed by the scroll restore's own timeout.
        loop = asyncio.get_running_loop()
        for _ in range(self._absorbed):
            self._undelivered += 1
            loop.call_soon(self._deliver)
        self._absorbed = 0

    def _deliver(self) -> None:
        self._undelivered -= 1
        self._task.cancel()

    async def deliver_before_exit(self) -> None:
        # The restore and fallback can finish without suspending, which would let the call return past a cancel.
        if self._undelivered:
            await asyncio.sleep(0)


async def _stitch_screenshots_off_loop(
    screenshots: list[bytes], positions: list[int], deferred: _DeferredCancellation
) -> bytes:
    """Caller holds the stitch admission. The submitted job cannot be interrupted, so cancellation waits for it."""
    collect_due: list[bool] = []
    job = asyncio.get_running_loop().run_in_executor(
        _STITCH_EXECUTOR,
        functools.partial(
            contextvars.copy_context().run, _stitch_screenshots_to_png, screenshots, positions, collect_due
        ),
    )
    try:
        while not job.done():
            try:
                await asyncio.wait((job,))
            except asyncio.CancelledError:
                deferred.absorb()
        return job.result()
    finally:
        if collect_due:
            _collect_after_stitch()


def _stitch_partial_frames(partial_frames: list[tuple[bytes, int]]) -> bytes | None:
    positions = [position for _, position in partial_frames]
    frame_sizes: list[tuple[int, int]] = []
    try:
        for frame, _ in partial_frames:
            with Image.open(BytesIO(frame)) as img:
                img.load()
                frame_sizes.append(img.size)
        # The merge only lines up a viewport that scrolled forward, by no more than its height, and has the
        # first viewport's size; keep frames up to the first seam that breaks this instead of reordering them.
        retained = 1
        while retained < len(partial_frames):
            step = positions[retained] - positions[retained - 1]
            if frame_sizes[retained] != frame_sizes[0] or not 0 < step <= frame_sizes[0][1]:
                break
            retained += 1
        png = _stitch_screenshots_to_png([frame for frame, _ in partial_frames[:retained]], positions[:retained])
    except Exception:
        LOG.warning(
            "Failed to stitch the viewports captured before the scrolling screenshot timed out",
            frame_count=len(positions),
            scroll_positions=positions,
            frame_sizes=frame_sizes,
            exc_info=True,
        )
        return None
    LOG.warning(
        "Scrolling screenshot timed out; keeping the viewports captured so far",
        incomplete_reason="capture_timeout",
        frame_count=len(positions),
        retained_frame_count=retained,
        scroll_positions=positions,
        frame_sizes=frame_sizes,
    )
    return png


def _close_screenshot_stitch_resources(
    images: list[Image.Image],
    merged_image: Image.Image | None,
    buffer: BytesIO | None,
) -> None:
    """Deterministically release the decoded viewport images, the stitched image, and the PNG buffer.

    ``_merge_images_by_position`` returns the sole input image for single-viewport input, so the
    merged image can alias ``images[0]``; dedupe by identity to avoid an invalid double-close.
    """
    seen_ids: set[int] = set()
    closeables: list[Image.Image] = list(images)
    if merged_image is not None:
        closeables.append(merged_image)
    for image in closeables:
        if id(image) in seen_ids:
            continue
        seen_ids.add(id(image))
        image.close()
    if buffer is not None:
        buffer.close()


# FileReader keeps the payload binary-safe without arrayBuffer/Uint8Array
# transcoding back across CDP.
_SAME_ORIGIN_FETCH_JS = """
async (args) => {
    try {
        const { url, maxSizeBytes, headers, redirect } = args;
        const response = await fetch(url, { headers: headers || {}, redirect: redirect || 'follow' });
        if (!response.ok) {
            return { ok: false, status: response.status };
        }
        const contentType = response.headers.get('content-type') || '';
        const contentDisposition = response.headers.get('content-disposition') || '';
        if (!response.body) return { ok: false, error: 'no_readable_stream' };
        const reader = response.body.getReader();
        const chunks = [];
        let total = 0;
        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            if (value) {
                total += value.byteLength;
                chunks.push(value);
                if (maxSizeBytes != null && total > maxSizeBytes) {
                    await reader.cancel();
                    return { ok: false, error: 'too_large', size: total };
                }
            }
        }
        const blob = new Blob(chunks);
        return await new Promise((resolve) => {
            const reader = new FileReader();
            reader.onloadend = () => {
                const result = reader.result || '';
                const comma = result.indexOf(',');
                if (comma === -1) {
                    resolve({ ok: false, error: 'no_data_url_payload' });
                    return;
                }
                resolve({ ok: true, base64: result.substring(comma + 1), contentType, contentDisposition });
            };
            reader.onerror = () => resolve({ ok: false, error: 'file_reader_error' });
            reader.readAsDataURL(blob);
        });
    } catch (err) {
        return { ok: false, error: String(err) };
    }
}
"""


def _blob_url_origin(blob_url: str) -> str | None:
    if not blob_url.startswith("blob:"):
        return None
    parsed = urllib.parse.urlparse(blob_url[len("blob:") :])
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _frame_origin(frame_url: str | None) -> str | None:
    if not frame_url:
        return None
    if frame_url.startswith("blob:"):
        return _blob_url_origin(frame_url)
    parsed = urllib.parse.urlparse(frame_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _frames_for_origin(page: Page, origin: str) -> list[Frame]:
    """Return frames whose origin matches the given origin, main frame first."""
    seen: set[int] = set()
    matches: list[Frame] = []
    candidates: list[Frame] = [page.main_frame, *page.frames]
    for frame in candidates:
        frame_id = id(frame)
        if frame_id in seen:
            continue
        seen.add(frame_id)
        try:
            frame_url = frame.url
        except Exception:
            continue
        if _frame_origin(frame_url) == origin:
            matches.append(frame)
    return matches


def _frames_for_blob_origin(page: Page, blob_origin: str) -> list[Frame]:
    """Return frames whose origin matches the blob's origin, main frame first."""
    return _frames_for_origin(page, blob_origin)


def _all_page_frames(page: Page) -> list[Frame]:
    """All frames on the page, main frame first, deduped."""
    seen: set[int] = set()
    frames: list[Frame] = []
    for frame in [page.main_frame, *page.frames]:
        frame_id = id(frame)
        if frame_id in seen:
            continue
        seen.add(frame_id)
        frames.append(frame)
    return frames


MAX_RETAINED_BLOB_COUNT = 8
MAX_RETAINED_BLOB_TOTAL_BYTES = 100 * 1024 * 1024

_BLOB_RETENTION_STATE_KEY = "__skyvernBlobRetention"
# Stable ownership brand + schema version. A same-name page global is only ever mutated, restored, or
# trusted as fresh when it carries this brand/version AND the full member schema below; anything else
# (a page's own global, a corrupt/partial state, or one whose wrappers are no longer the active URL
# methods) is left untouched and never read as owned.
_BLOB_RETENTION_BRAND = "skyvern.blobRetention"
_BLOB_RETENTION_VERSION = 1

# Injected into every retention JS block. `isOwned` validates the complete schema needed for safe
# exact-native restoration (origCreate/origRevoke), retained-map clearing/revocation (retained/deferred),
# wrapper identity (wrapCreate/wrapRevoke), and closure neutralization (active). Restores compare each
# URL method to its exact Skyvern wrapper independently, so a page hook is never clobbered.
_BLOB_RETENTION_OWNERSHIP_JS = f"""
    const KEY = '{_BLOB_RETENTION_STATE_KEY}';
    const BRAND = '{_BLOB_RETENTION_BRAND}';
    const VERSION = {_BLOB_RETENTION_VERSION};
    const isOwned = (s) => !!s && s.brand === BRAND && s.version === VERSION
        && typeof s.origCreate === 'function' && typeof s.origRevoke === 'function'
        && (s.retained instanceof Map) && (s.deferred instanceof Set)
        && typeof s.wrapCreate === 'function' && typeof s.wrapRevoke === 'function'
        && typeof s.active === 'boolean';
"""

# Wrap URL.createObjectURL/revokeObjectURL in the page realm so a PDF-shaped object URL minted during
# the action window survives a synchronous revoke long enough for the in-page read to recover its bytes.
# Both wrappers return their native values; only PDF-typed (or untyped) blobs are retained, bounded by
# count and total size; every other blob revokes natively so unrelated downloads are unaffected.
_BLOB_RETENTION_INSTALL_JS = (
    "(config) => {"
    + _BLOB_RETENTION_OWNERSHIP_JS
    + """
    if (Object.prototype.hasOwnProperty.call(window, KEY)) {
        const existing = window[KEY];
        // Any existing own property that is not a valid owned state is foreign (a page's own global,
        // including a null/undefined placeholder): never overwrite, delete, or modify it, and never touch
        // the URL methods. Fail open (no retention).
        if (!isOwned(existing)) return false;
        // Valid owned stale state (a prior window that never tore down), possibly with the page having
        // rewrapped one or both URL methods. Neutralize the closures first, settle the deferred revokes,
        // restore ONLY each method that still directly equals our wrapper (preserve any page hook), clear
        // the maps, and drop the state — regardless of any wrapper mismatch — so no prior key stays fresh.
        existing.active = false;
        try {
            if (URL.createObjectURL === existing.wrapCreate) URL.createObjectURL = existing.origCreate;
            if (URL.revokeObjectURL === existing.wrapRevoke) URL.revokeObjectURL = existing.origRevoke;
            for (const url of existing.deferred) { try { Reflect.apply(existing.origRevoke, URL, [url]); } catch (e) {} }
            existing.retained.clear();
            existing.deferred.clear();
        } catch (e) { return false; }
        try { delete window[KEY]; } catch (e) {}
        // If the owned state could not be dropped, do not overwrite it or patch the URL methods.
        if (Object.prototype.hasOwnProperty.call(window, KEY)) return false;
    }
    // Capture whatever the current methods are now — a restored native, or a page hook we preserved. Keep
    // the exact function objects (not .bind(URL) wrappers) so teardown restores them by identity; call
    // them with an explicit URL receiver via Reflect.apply at the call sites instead.
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const state = {
        brand: BRAND,
        version: VERSION,
        active: true,
        origCreate: origCreate,
        origRevoke: origRevoke,
        retained: new Map(),
        deferred: new Set(),
        totalBytes: 0,
        maxCount: config.maxCount,
        maxTotalBytes: config.maxTotalBytes,
    };
    // The wrappers retain/defer only while state.active. Once teardown or a stale rearm flips it off,
    // a closure orphaned inside a third-party wrapper chain degrades to a pure native pass-through.
    const wrapCreate = function (obj) {
        const url = Reflect.apply(origCreate, URL, arguments);
        try {
            if (state.active && typeof Blob !== 'undefined' && obj instanceof Blob) {
                const type = (obj.type || '').toLowerCase();
                const size = obj.size || 0;
                const pdfish = type === 'application/pdf' || type === '';
                if (pdfish && state.retained.size < state.maxCount && (state.totalBytes + size) <= state.maxTotalBytes) {
                    state.retained.set(url, obj);
                    state.totalBytes += size;
                }
            }
        } catch (e) {}
        return url;
    };
    const wrapRevoke = function (url) {
        if (state.active && state.retained.has(url)) {
            state.deferred.add(url);
            return undefined;
        }
        return Reflect.apply(origRevoke, URL, arguments);
    };
    state.wrapCreate = wrapCreate;
    state.wrapRevoke = wrapRevoke;
    // Publish and verify ownership BEFORE patching either URL method. A non-writable same-name property
    // makes this assignment a silent no-op; if the state did not take, change nothing else and fail open.
    try { window[KEY] = state; } catch (e) { return false; }
    if (window[KEY] !== state) return false;
    URL.createObjectURL = wrapCreate;
    URL.revokeObjectURL = wrapRevoke;
    // Partial patch (e.g. a frozen URL method): roll back only the method that actually took, neutralize
    // and drop the just-published state, and fail open with the methods at their pre-install identities.
    if (URL.createObjectURL !== wrapCreate || URL.revokeObjectURL !== wrapRevoke) {
        state.active = false;
        if (URL.createObjectURL === wrapCreate) URL.createObjectURL = origCreate;
        if (URL.revokeObjectURL === wrapRevoke) URL.revokeObjectURL = origRevoke;
        try { delete window[KEY]; } catch (e) { window[KEY] = undefined; }
        return false;
    }
    return true;
}
"""
)

_BLOB_RETENTION_TEARDOWN_JS = (
    "() => {"
    + _BLOB_RETENTION_OWNERSHIP_JS
    + """
    const state = window[KEY];
    if (state === undefined || state === null) return false;
    // Foreign / corrupt same-name global: never touch a property we do not own.
    if (!isOwned(state)) return false;
    // Neutralize first: any wrapper closure still captured in a third-party chain must stop retaining
    // and deferring the moment we tear down, even though we cannot pull it out of that chain.
    state.active = false;
    try {
        // Restore each URL method independently: if one still directly equals our wrapper, restore that
        // saved exact method; if the other was replaced later by the page, preserve that later method so
        // we never clobber it.
        if (URL.createObjectURL === state.wrapCreate) URL.createObjectURL = state.origCreate;
        if (URL.revokeObjectURL === state.wrapRevoke) URL.revokeObjectURL = state.origRevoke;
        for (const url of state.deferred) { try { Reflect.apply(state.origRevoke, URL, [url]); } catch (e) {} }
        state.retained.clear();
        state.deferred.clear();
    } finally {
        try { delete window[KEY]; } catch (e) { window[KEY] = undefined; }
    }
    return true;
}
"""
)


async def _evaluate_in_all_frames(page: Page, expression: str, arg: Any, *, workflow_run_id: str | None) -> None:
    main_frame = page.main_frame
    for frame in _all_page_frames(page):
        try:
            if frame is main_frame:
                await evaluate_in_main_world(page, expression, arg)
            else:
                await frame.evaluate(expression, arg)
        except Exception:
            # Best effort: a torn-down or navigating frame just misses this window. No URL/customer
            # data is logged, and a failure here must never break the action.
            LOG.debug("blob URL retention could not reach a frame", workflow_run_id=workflow_run_id)


async def install_blob_url_retention(
    page: Page,
    *,
    max_retained_count: int = MAX_RETAINED_BLOB_COUNT,
    max_total_bytes: int = MAX_RETAINED_BLOB_TOTAL_BYTES,
    workflow_run_id: str | None = None,
) -> None:
    """Retain PDF-shaped object URLs minted during the action window against a synchronous revoke.

    Installed into the page's realms before the download-triggering click; paired with
    ``teardown_blob_url_retention`` which performs the deferred revokes and restores the originals.
    """
    config = {"maxCount": max_retained_count, "maxTotalBytes": max_total_bytes}
    await _evaluate_in_all_frames(page, _BLOB_RETENTION_INSTALL_JS, config, workflow_run_id=workflow_run_id)


async def teardown_blob_url_retention(page: Page, *, workflow_run_id: str | None = None) -> None:
    await _evaluate_in_all_frames(page, _BLOB_RETENTION_TEARDOWN_JS, None, workflow_run_id=workflow_run_id)


# Read-only probe of the retention state installed by _BLOB_RETENTION_INSTALL_JS. Returns only
# booleans: whether this realm exposes a Skyvern-owned retention state, and whether the passed URL is a
# live key in its retained Map. A foreign / corrupt same-name global fails closed (never trusted). The
# URL crosses into page JS but never comes back out and is never logged.
_BLOB_RETENTION_PROBE_JS = (
    "(url) => {"
    + _BLOB_RETENTION_OWNERSHIP_JS
    + """
    const state = window[KEY];
    // Require a valid owned AND active state: a stale cleanup can flip active off while retained keys
    // linger, and those must never be trusted as action-fresh.
    if (!isOwned(state) || state.active !== true) {
        return { observed: false, retained: false };
    }
    return { observed: true, retained: state.retained.has(url) };
}
"""
)


class BlobActionFreshness(NamedTuple):
    state_observed: bool
    retained: bool


def _blob_freshness_probe_frames(page: Page, blob_origin: str) -> list[Frame]:
    """Frames to probe for a blob's retention state: those at the blob origin (the creator realm is
    same-origin as the blob) plus indeterminate-origin frames (``about:blank``/``srcdoc``) that may
    inherit the creator origin. Main frame first, deduped."""
    seen: set[int] = set()
    frames: list[Frame] = []
    for frame in [page.main_frame, *page.frames]:
        frame_id = id(frame)
        if frame_id in seen:
            continue
        seen.add(frame_id)
        try:
            origin = _frame_origin(frame.url)
        except Exception:
            # An unreadable frame url is indeterminate; include it and let the probe best-effort.
            frames.append(frame)
            continue
        if origin == blob_origin or origin is None:
            frames.append(frame)
    return frames


async def probe_blob_action_freshness(
    page: Page,
    blob_url: str,
    *,
    workflow_run_id: str | None = None,
) -> BlobActionFreshness:
    """Whether ``blob_url`` (fragment-stripped) is a live key in a ``__skyvernBlobRetention.retained``
    Map in any realm relevant to its origin — proof it was minted through the pre-click retention
    wrapper during this action window.

    The blob creator realm is not necessarily the frame displaying it (main/parent may mint the blob
    and assign it to an iframe ``src``), so this probes the blob-origin frames plus indeterminate-origin
    frames. Main frame routes through ``evaluate_in_main_world``; sub-frames through ``frame.evaluate``.
    Only booleans cross the boundary; the URL is passed in but never logged or returned. Best-effort per
    realm: a probe failure in one frame never raises and the verdict rests on the other realms. Returns
    ``(state_observed, retained)`` — both False when no realm exposes retention state, so the caller
    fails closed.
    """
    blob_origin = _blob_url_origin(blob_url)
    if blob_origin is None:
        return BlobActionFreshness(state_observed=False, retained=False)

    frames = _blob_freshness_probe_frames(page, blob_origin)
    main_frame = page.main_frame
    state_observed = False
    retained = False
    for frame in frames:
        try:
            if frame is main_frame:
                result = await evaluate_in_main_world(page, _BLOB_RETENTION_PROBE_JS, blob_url)
            else:
                result = await frame.evaluate(_BLOB_RETENTION_PROBE_JS, blob_url)
        except Exception:
            LOG.debug("blob action-freshness probe could not reach a frame", workflow_run_id=workflow_run_id)
            continue
        if not isinstance(result, dict):
            continue
        if result.get("observed"):
            state_observed = True
            if result.get("retained"):
                retained = True
    return BlobActionFreshness(state_observed=state_observed, retained=retained)


def pop_destination_facts(nodes: object) -> dict[str, dict]:
    """Strip SKY-12875 destination facts out of scraper payloads, in place, at the JS->Python
    boundary. Every downstream consumer — element hashes and cached-action matching, persisted
    skyvern_element_data (DB rows and the public SDK Action type), the element-tree artifact,
    prompt building, incremental dropdown dedup — then sees dicts byte-identical to a build that
    never captured facts.

    Only a MAPPING-valued ``destination`` is ours. ``<div destination="shipping">`` is ordinary
    markup on ordinary sites, and every attribute is collected verbatim into ``attributes``, so a
    key-name-only match deleted page content — changing hashes, cached matching, prompts and
    persisted rows on pages that have nothing to do with this feature, and in disabled mode it
    also let the page seed the sidecar with an arbitrary id. DOM attribute values are always
    strings, so the page cannot forge the mapping shape through that channel; our facts are always
    mappings.

    The walk is DEEP: every nested dict and list at any depth is visited, because a hostile
    wrapper around the page-global builder can relocate a fact into a nested position (an
    attribute value, a grandchild) where a children-only walk would miss it. A wrapper that
    RENAMES the key is fabricating arbitrary payload content, which was possible before facts
    existed and is out of this strip's scope. The strip itself stays unconditional in both policy
    modes — it is protection against wrapper INJECTION, not capture cost — while capture is
    flag-gated so disabled mode does no fact work. The sidecar is keyed by element id and is
    consumed only by the observation epoch; the payload is page-controlled, so any shape is
    tolerated and cycles (reconstructable via Playwright's ref protocol) terminate via the
    seen-set instead of hanging the worker.
    """
    facts: dict[str, dict] = {}
    stack = list(nodes) if isinstance(nodes, list) else []
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        if isinstance(node.get("destination"), dict):
            destination = node.pop("destination")
            element_id = node.get("id")
            if isinstance(element_id, str) and element_id:
                facts[element_id] = destination
        stack.extend(node.values())
    return facts


@dataclasses.dataclass(frozen=True)
class ElementScrollMetrics:
    scroll_top: float
    client_height: float
    scroll_height: float

    @property
    def at_bottom(self) -> bool:
        # Fractional device-pixel ratios leave scroll_top + client_height a sub-pixel short of
        # scroll_height even when the container is really scrolled all the way down.
        return self.scroll_top + self.client_height >= self.scroll_height - 1


class SkyvernFrame:
    engine_selection: BrowserEngineSelection | None = None

    @staticmethod
    async def evaluate(
        frame: Page | Frame,
        expression: str,
        arg: Any | None = None,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        engine_selection: BrowserEngineSelection | None = None,
        *,
        force_cdp: bool = False,
        deadline: float | None = None,
        check_active: Callable[[], None] | None = None,
    ) -> Any:
        async def evaluate_expression() -> Any:
            if check_active is not None:
                check_active()
            return await _dispatch_evaluate(frame, expression, arg, force_cdp=force_cdp)

        async def bootstrap_expression() -> Any:
            if check_active is not None:
                check_active()
            return await _dispatch_dom_utils_bootstrap(frame, arg, force_cdp=force_cdp)

        deadline_kwargs: dict[str, Any] = {"deadline": deadline} if deadline is not None else {}
        if check_active is not None:
            deadline_kwargs["check_active"] = check_active
        return await SkyvernFrame._evaluate_expression(
            frame=frame,
            expression=expression,
            evaluate_expression=evaluate_expression,
            timeout_ms=timeout_ms,
            engine_selection=engine_selection,
            bootstrap_expression=bootstrap_expression,
            **deadline_kwargs,
        )

    @staticmethod
    async def evaluate_on_element(
        frame: Page | Frame,
        element: ElementHandle,
        expression: str,
        arg: Any | None = None,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        engine_selection: BrowserEngineSelection | None = None,
    ) -> Any:
        # Runs in the context that produced ``element``; ``frame`` only labels browser-health accounting. A destroyed
        # context invalidates the handle itself, so navigation recovery could only retry a handle that cannot answer.
        return await SkyvernFrame._evaluate_expression(
            frame=frame,
            expression=expression,
            evaluate_expression=lambda: element.evaluate(expression, arg),
            timeout_ms=timeout_ms,
            engine_selection=engine_selection,
            recover_navigation=False,
        )

    @staticmethod
    async def _evaluate_expression(
        frame: Page | Frame,
        expression: str,
        evaluate_expression: Callable[[], Awaitable[Any]],
        timeout_ms: float,
        engine_selection: BrowserEngineSelection | None = None,
        deadline: float | None = None,
        bootstrap_expression: Callable[[], Awaitable[Any]] | None = None,
        recover_navigation: bool = True,
        check_active: Callable[[], None] | None = None,
    ) -> Any:
        if isinstance(expression, _DomUtilsExpression):
            if bootstrap_expression is None:
                raise RuntimeError("domUtils expression requires a matching-world bootstrap")
            guarded_evaluate = evaluate_expression

            async def evaluate_expression() -> Any:
                for _ in range(_NAVIGATION_RECOVERY_MAX_ATTEMPTS):
                    result = await guarded_evaluate()
                    if not _is_dom_utils_missing_result(result):
                        return result
                    # The guarded expression returned before invoking the built-in operation, so
                    # installing helpers and trying it again cannot repeat caller-visible effects.
                    await bootstrap_expression()
                raise RuntimeError("domUtils helpers remained unavailable after bootstrap")

        loop = asyncio.get_running_loop()
        deadline = deadline if deadline is not None else loop.time() + timeout_ms / 1000
        try:
            async with asyncio.timeout_at(deadline):
                result = await cancellable_driver_call(evaluate_expression)
        except asyncio.TimeoutError as error:
            skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
            # Re-raised and handled by the caller (scrape retries / failure classification),
            # so this is not the failure boundary; log without a traceback at warning.
            LOG.warning("Skyvern timed out trying to analyze the page", expression=expression[:200])
            raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page") from error
        except RuntimeError as e:
            # `evaluate_in_main_world` raises RuntimeError on Runtime.evaluate
            # exception payloads; only navigation-context-lost text recovers here.
            error_msg = str(e)
            if not recover_navigation or not _is_navigation_context_lost(error_msg):
                raise
            return await SkyvernFrame._evaluate_with_navigation_recovery(
                frame=frame,
                expression=expression,
                evaluate_expression=evaluate_expression,
                timeout_ms=timeout_ms,
                initial_error=error_msg,
                engine_selection=engine_selection,
                deadline=deadline,
                **({"check_active": check_active} if check_active is not None else {}),
            )
        except Exception as e:
            # A driver-native error from THIS run's engine (stock Playwright when no engine is
            # pinned). A foreign engine's error, or an unrelated exception, is not ours: re-raise it
            # unchanged. Cancellation (BaseException, not Exception) is never caught here.
            if not _is_engine_error(e, engine_selection):
                raise
            error_msg = str(e)
            if not recover_navigation or not _is_navigation_context_lost(error_msg):
                raise
            return await SkyvernFrame._evaluate_with_navigation_recovery(
                frame=frame,
                expression=expression,
                evaluate_expression=evaluate_expression,
                timeout_ms=timeout_ms,
                initial_error=error_msg,
                engine_selection=engine_selection,
                deadline=deadline,
                **({"check_active": check_active} if check_active is not None else {}),
            )
        skyvern_context.record_browser_success()
        return result

    @staticmethod
    async def _evaluate_with_navigation_recovery(
        frame: Page | Frame,
        expression: str,
        evaluate_expression: Callable[[], Awaitable[Any]],
        timeout_ms: float,
        initial_error: str,
        engine_selection: BrowserEngineSelection | None = None,
        deadline: float | None = None,
        check_active: Callable[[], None] | None = None,
    ) -> Any:
        # Multi-hop SSO/OIDC flows (especially response_mode=form_post) can destroy
        # the JS execution context several times in a row as the page auto-submits
        # through redirects. Wait for the page to settle between attempts instead
        # of racing the next navigation. The whole recovery shares one monotonic
        # deadline so retries can't compound into many multiples of timeout_ms.
        per_attempt_seconds = timeout_ms / 1000
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + per_attempt_seconds * _NAVIGATION_RECOVERY_MAX_ATTEMPTS

        def _remaining_seconds() -> float:
            return max(0.0, deadline - loop.time())

        last_error_msg = initial_error
        check_active = check_active or (lambda: None)
        for attempt in range(1, _NAVIGATION_RECOVERY_MAX_ATTEMPTS + 1):
            check_active()
            if _remaining_seconds() <= 0:
                LOG.warning(
                    "Skyvern timed out trying to analyze the page after navigation recovery",
                    expression=expression[:200],
                )
                skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
                raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page")

            LOG.warning(
                "JS execution context lost (likely due to page navigation), re-injecting domUtils.js and retrying",
                attempt=attempt,
                expression=expression[:200],
                error=last_error_msg[:200],
            )
            settle_ms = min(_NAVIGATION_SETTLE_TIMEOUT_MS, _remaining_seconds() * 1000)
            await _wait_for_navigation_settle(frame, timeout_ms=settle_ms, engine_selection=engine_selection)
            check_active()

            # The bootstrap call already IS the domUtils.js injection, so the retry below
            # re-injects it anyway; a separate injection pass would spend a second attempt
            # budget on identical work and halve the attempts that fit in the deadline.
            if expression != JS_FUNCTION_DEFS:
                inject_budget = min(per_attempt_seconds, _remaining_seconds())
                if inject_budget <= 0:
                    LOG.warning(
                        "Skyvern timed out trying to analyze the page after navigation recovery",
                        expression=expression[:200],
                    )
                    skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
                    raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page")
                try:
                    async with asyncio.timeout(inject_budget):
                        # Same dispatch helper so a prefixed Page re-injects
                        # JS_FUNCTION_DEFS via Runtime.evaluate (preserving the marker).
                        await cancellable_driver_call(lambda: _dispatch_evaluate(frame, JS_FUNCTION_DEFS, None))
                except asyncio.TimeoutError as error:
                    LOG.warning(
                        "Skyvern timed out trying to analyze the page during domUtils.js re-injection",
                        expression=expression[:200],
                        exc_info=True,
                    )
                    skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
                    raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page") from error
                except Exception as inject_err:
                    check_active()
                    # RuntimeError (main-world Runtime.evaluate payloads) is engine-agnostic; the
                    # driver-native failure routes through the per-run engine identity. A foreign
                    # error is re-raised; cancellation never reaches here.
                    if not (isinstance(inject_err, RuntimeError) or _is_engine_error(inject_err, engine_selection)):
                        raise
                    last_error_msg = str(inject_err)
                    if attempt == _NAVIGATION_RECOVERY_MAX_ATTEMPTS or not _is_navigation_context_lost(last_error_msg):
                        LOG.warning(
                            "Re-injection of domUtils.js also failed, page may still be navigating",
                            attempts=attempt,
                        )
                        raise
                    continue

            retry_budget = min(per_attempt_seconds, _remaining_seconds())
            if retry_budget <= 0:
                LOG.warning(
                    "Skyvern timed out trying to analyze the page after navigation recovery",
                    expression=expression[:200],
                )
                skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
                raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page")
            try:
                check_active()
                async with asyncio.timeout(retry_budget):
                    result = await cancellable_driver_call(evaluate_expression)
                # The final evaluate answered, so this run-wide health tally is no longer stale.
                skyvern_context.record_browser_success()
                return result
            except asyncio.TimeoutError as error:
                LOG.warning(
                    "Skyvern timed out on retry after JS context re-injection",
                    expression=expression[:200],
                    exc_info=True,
                )
                skyvern_context.record_browser_timeout(BrowserOperation.EVALUATE, frame_kind=frame_kind_of(frame))
                raise SkyvernPageAnalysisTimeout("Skyvern timed out trying to analyze the page") from error
            except Exception as retry_err:
                if not (isinstance(retry_err, RuntimeError) or _is_engine_error(retry_err, engine_selection)):
                    raise
                last_error_msg = str(retry_err)
                if attempt == _NAVIGATION_RECOVERY_MAX_ATTEMPTS or not _is_navigation_context_lost(last_error_msg):
                    raise

        # The loop either returns or raises; this is unreachable but keeps mypy happy.
        raise PlaywrightError(last_error_msg)

    @staticmethod
    async def get_url(frame: Page | Frame) -> str:
        return await SkyvernFrame.evaluate(frame=frame, expression="() => document.location.href")

    @staticmethod
    async def read_blob_url_bytes(
        page: Page,
        blob_url: str,
        workflow_run_id: str | None = None,
        max_size_bytes: int | None = None,
        probe: bool = False,
        raise_too_large: bool = False,
    ) -> bytes | None:
        """Read Blob bytes for existing callers that do not need the media type."""
        result = await SkyvernFrame.read_blob_url_bytes_and_content_type(
            page=page,
            blob_url=blob_url,
            workflow_run_id=workflow_run_id,
            max_size_bytes=max_size_bytes,
            probe=probe,
            raise_too_large=raise_too_large,
        )
        return result[0] if result is not None else None

    @staticmethod
    async def read_blob_url_bytes_and_content_type(
        page: Page,
        blob_url: str,
        workflow_run_id: str | None = None,
        max_size_bytes: int | None = None,
        probe: bool = False,
        raise_too_large: bool = False,
        check_active: Callable[[], None] | None = None,
    ) -> tuple[bytes, str] | None:
        """Read Blob bytes and the media type exposed by its fetch response."""
        # probe=True is for best-effort multi-page fallback where the caller tries every open
        # page; expected misses on non-owning pages shouldn't spam ERROR/WARN logs, so downgrade
        # give-up/retry logging to debug. The final failure signal stays with the caller.
        give_up_log = LOG.debug if probe else LOG.error
        retry_log = LOG.debug if probe else LOG.warning

        check_active = check_active or (lambda: None)
        check_active()
        blob_origin = _blob_url_origin(blob_url)
        if blob_origin is not None:
            frames = _frames_for_blob_origin(page, blob_origin)
        elif blob_url.startswith("blob:"):
            # Opaque-origin blobs (blob:null/...) from sandboxed iframes or data: documents have
            # no matchable origin — probe every frame since we can't identify the owner by origin.
            frames = _all_page_frames(page)
        else:
            give_up_log("blob URL read aborted: not a blob URL", workflow_run_id=workflow_run_id)
            return None

        if not frames:
            give_up_log("blob URL read found no candidate frame", workflow_run_id=workflow_run_id)
            return None

        # blob.size is checked in-page against this before the payload is serialized.
        blob_arg: dict[str, Any] = {"url": blob_url, "maxSizeBytes": max_size_bytes}
        main_frame = page.main_frame
        for frame in frames:
            check_active()
            try:
                # Main-frame routes through evaluate_in_main_world so any
                # context-level main-world prefix stays attached; sub-frames use
                # frame.evaluate (main-world prefixes are page-scoped).
                if frame is main_frame:
                    result = await evaluate_in_main_world(page, _SAME_ORIGIN_FETCH_JS, blob_arg)
                else:
                    result = await frame.evaluate(_SAME_ORIGIN_FETCH_JS, blob_arg)
            except Exception:
                check_active()
                retry_log(
                    "blob URL in-frame fetch raised; trying next frame if any",
                    workflow_run_id=workflow_run_id,
                    exc_info=True,
                )
                continue
            check_active()
            if isinstance(result, dict) and result.get("error") == "too_large":
                LOG.warning(
                    "blob URL exceeds max size; not reading",
                    workflow_run_id=workflow_run_id,
                    size=result.get("size"),
                    max_size_bytes=max_size_bytes,
                )
                if raise_too_large:
                    raise BlobTooLargeError
                return None
            if not isinstance(result, dict) or not result.get("ok"):
                retry_log(
                    "blob URL in-frame fetch returned not-ok; trying next frame if any",
                    workflow_run_id=workflow_run_id,
                    result=result if isinstance(result, dict) else None,
                )
                continue
            b64_payload = result.get("base64")
            if not isinstance(b64_payload, str):
                retry_log(
                    "blob URL in-frame fetch returned non-string payload; trying next frame if any",
                    workflow_run_id=workflow_run_id,
                )
                continue
            content_type = result.get("contentType", "")
            if not isinstance(content_type, str):
                content_type = ""
            try:
                return base64.b64decode(b64_payload, validate=True), content_type
            except Exception:
                retry_log(
                    "blob URL in-frame fetch payload was not valid base64; trying next frame if any",
                    workflow_run_id=workflow_run_id,
                    exc_info=True,
                )
                continue

        give_up_log(
            "blob URL read could not retrieve bytes from any matching frame",
            workflow_run_id=workflow_run_id,
        )
        return None

    @staticmethod
    async def read_http_url_bytes(
        page: Page,
        url: str,
        workflow_run_id: str | None = None,
        max_size_bytes: int | None = None,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        headers: dict[str, str] | None = None,
        redirect: Literal["follow", "error"] = "follow",
        check_active: Callable[[], None] | None = None,
    ) -> bytes | None:
        response = await SkyvernFrame.read_http_url_response(
            page,
            url,
            workflow_run_id=workflow_run_id,
            max_size_bytes=max_size_bytes,
            timeout_ms=timeout_ms,
            headers=headers,
            redirect=redirect,
            check_active=check_active,
        )
        return response.body if response is not None else None

    @staticmethod
    async def read_http_url_response(
        page: Page,
        url: str,
        workflow_run_id: str | None = None,
        max_size_bytes: int | None = None,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        headers: dict[str, str] | None = None,
        redirect: Literal["follow", "error"] = "follow",
        check_active: Callable[[], None] | None = None,
    ) -> HttpUrlResponse | None:
        """Fetch an http(s) URL's bytes via an in-page fetch() inside a same-origin frame.

        Recovers a resource whose inline iframe render was refused by a frame-embedding policy
        while its bytes stay retrievable same-origin (session cookies + connect-src apply to a
        same-origin fetch). Returns None for non-http(s) URLs, when no same-origin frame exists,
        or when every candidate frame's fetch fails.

        ``timeout_ms`` is the per-fetch evaluate timeout (default matches SkyvernFrame.evaluate);
        a caller with a larger whole-operation budget can widen it so a slow-but-alive server
        isn't rejected by the generic action timeout.
        """
        lifetime_kwargs: dict[str, Any] = {"check_active": check_active} if check_active is not None else {}
        check_active = check_active or (lambda: None)
        check_active()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        frames = _frames_for_origin(page, f"{parsed.scheme}://{parsed.netloc}")
        if not frames:
            LOG.debug("same-origin URL read found no matching frame", workflow_run_id=workflow_run_id)
            return None

        # _SAME_ORIGIN_FETCH_JS is a plain fetch(); reused here for http(s) recovery.
        fetch_arg: dict[str, Any] = {"url": url, "maxSizeBytes": max_size_bytes, "redirect": redirect}
        if headers:
            fetch_arg["headers"] = headers
        main_frame = page.main_frame
        for frame in frames:
            check_active()
            # Route the main frame through the Page so SkyvernFrame.evaluate can attach any
            # context-level main-world prefix; sub-frames evaluate in-frame (prefixes are
            # page-scoped). SkyvernFrame.evaluate centralizes the main-world dispatch, timeout,
            # and navigation-context recovery.
            target: Page | Frame = page if frame is main_frame else frame
            try:
                result = await SkyvernFrame.evaluate(
                    frame=target,
                    expression=_SAME_ORIGIN_FETCH_JS,
                    arg=fetch_arg,
                    timeout_ms=timeout_ms,
                    **lifetime_kwargs,
                )
            except Exception:
                check_active()
                LOG.debug(
                    "same-origin URL in-frame fetch raised; trying next frame if any",
                    workflow_run_id=workflow_run_id,
                    exc_info=True,
                )
                continue
            check_active()
            if isinstance(result, dict) and result.get("error") == "too_large":
                LOG.warning(
                    "same-origin URL exceeds max size; not reading",
                    workflow_run_id=workflow_run_id,
                    size=result.get("size"),
                    max_size_bytes=max_size_bytes,
                )
                return None
            if not isinstance(result, dict) or not result.get("ok"):
                continue
            b64_payload = result.get("base64")
            if not isinstance(b64_payload, str):
                continue
            try:
                body = base64.b64decode(b64_payload, validate=True)
            except Exception:
                continue
            return HttpUrlResponse(
                body, str(result.get("contentType") or ""), str(result.get("contentDisposition") or "")
            )
        return None

    # -- cursor overlay helpers ------------------------------------------------

    @staticmethod
    async def ensure_cursor_overlay_loaded(page: Page) -> None:
        """Inject ``cursorOverlay.js`` into *page* if not already present."""
        is_loaded = await SkyvernFrame.evaluate(page, "() => !!window.__pwCursorInit")
        if not is_loaded:
            await SkyvernFrame.evaluate(page, _CURSOR_OVERLAY_JS)

    @staticmethod
    async def cursor_init(page: Page) -> None:
        """Create the cursor dot and inject CSS keyframes."""
        await SkyvernFrame.evaluate(page, "() => __pwCursorInit()")

    @staticmethod
    async def cursor_move(page: Page, x: float, y: float) -> None:
        """Move cursor to *(x, y)* and leave interpolated trail dots."""
        await SkyvernFrame.evaluate(page, "(pos) => __pwCursorMove(pos)", [x, y])

    @staticmethod
    async def cursor_click_ring(page: Page, x: float, y: float) -> None:
        """Spawn an expanding ring animation at *(x, y)*."""
        await SkyvernFrame.evaluate(page, "(pos) => __pwCursorClickRing(pos)", [x, y])

    @staticmethod
    async def hide_cursor_overlay(page: Page) -> None:
        """Hide all ``[data-pw-overlay]`` elements (for screenshots)."""
        await SkyvernFrame.evaluate(page, "() => { if (window.__pwCursorHide) __pwCursorHide(); }")

    @staticmethod
    async def show_cursor_overlay(page: Page) -> None:
        """Re-show all ``[data-pw-overlay]`` elements after screenshots."""
        await SkyvernFrame.evaluate(page, "() => { if (window.__pwCursorShow) __pwCursorShow(); }")

    @staticmethod
    @traced(name="skyvern.browser.scrolling_screenshot")
    async def take_scrolling_screenshot(
        page: Page,
        file_path: str | None = None,
        timeout: float = SettingsManager.get_settings().BROWSER_SCREENSHOT_TIMEOUT_MS,
        mode: ScreenshotMode = ScreenshotMode.DETAILED,
        scrolling_number: int = SettingsManager.get_settings().MAX_NUM_SCREENSHOTS,
        engine_selection: BrowserEngineSelection | None = None,
        runtime_context: BrowserRuntimeLogContext | None = None,
        keep_partial_on_timeout: bool = False,
        animations: Literal["allow", "disabled"] = "disabled",
        caret: Literal["hide", "initial"] = "hide",
        record_health: bool = True,
        on_unanswered: Callable[[UnansweredRawCapture], None] | None = None,
        before_capture: Callable[[], Awaitable[None]] | None = None,
        after_capture: Callable[[], Awaitable[None]] | None = None,
    ) -> bytes:
        """``timeout`` (ms) is one deadline over setup, viewports, rescue and scroll restore; an ineligible
        ``scrolling_number<=0`` capture, helper cleanup and a driver ignoring its own timeout can overshoot it. On expiry with ``keep_partial_on_timeout``,
        captured viewports are stitched and returned, not written to ``file_path``; ``on_unanswered`` owns, and
        must release, a raw capture still unanswered at the deadline."""
        if on_unanswered is not None and (record_health or scrolling_number > 0):
            raise ValueError("on_unanswered needs a health-silent capture of the current viewport only")
        context = BrowserRuntimeLogContext.current()
        started = _monotonic()
        partial_frames: list[tuple[bytes, int]] | None = [] if keep_partial_on_timeout else None
        try:
            return await SkyvernFrame._take_scrolling_screenshot(
                page=page,
                file_path=file_path,
                timeout=timeout,
                mode=mode,
                scrolling_number=scrolling_number,
                engine_selection=engine_selection,
                partial_frames=partial_frames,
                animations=animations,
                caret=caret,
                record_health=record_health,
                on_unanswered=on_unanswered,
                before_capture=before_capture,
                after_capture=after_capture,
            )
        except Exception as exc:
            # Observe only the terminal request, after local timeout conversion and all fallbacks;
            # caller-owned cancellation bypasses this handler, and telemetry cannot replace the error.
            with contextlib.suppress(Exception):
                if record_health and not isinstance(exc, CaptureHookFailed):
                    log_screenshot_failure(
                        LOG,
                        context=context.with_browser_dimensions_of(runtime_context),
                        outcome=screenshot_failure_outcome(exc, engine_selection),
                        timeout_ms=timeout,
                        elapsed_ms=(_monotonic() - started) * 1000,
                    )
            if partial_frames and isinstance(exc, TimeoutError):
                admission = _stitch_admission()
                async with admission:
                    partial = _stitch_partial_frames(partial_frames)
                if partial is not None:
                    return partial
            raise

    @staticmethod
    async def _take_scrolling_screenshot(
        page: Page,
        file_path: str | None,
        timeout: float,
        mode: ScreenshotMode,
        scrolling_number: int,
        engine_selection: BrowserEngineSelection | None,
        partial_frames: list[tuple[bytes, int]] | None = None,
        animations: Literal["allow", "disabled"] = "disabled",
        caret: Literal["hide", "initial"] = "hide",
        record_health: bool = True,
        on_unanswered: Callable[[UnansweredRawCapture], None] | None = None,
        before_capture: Callable[[], Awaitable[None]] | None = None,
        after_capture: Callable[[], Awaitable[None]] | None = None,
    ) -> bytes:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout / 1000
        capture = _CaptureDeadline(
            at=deadline,
            animations=animations,
            caret=caret,
            record_health=record_health,
            on_unanswered=on_unanswered,
        )
        # Outside the outer deadline: an ineligible capture keeps its full timeout and terminal mapping. An eligible
        # one ends by ``capture.at`` when Playwright honors its timeout; otherwise ``under_action_deadline`` bounds it.
        if scrolling_number <= 0:
            return await _current_viewpoint_screenshot_helper(
                page=page,
                file_path=file_path,
                timeout=timeout,
                mode=mode,
                engine_selection=engine_selection,
                capture=capture,
                before_capture=before_capture,
                after_capture=after_capture,
            )

        if scrolling_number > SettingsManager.get_settings().MAX_NUM_SCREENSHOTS:
            LOG.warning(
                "scrolling_number is greater than the max number of screenshots, setting it to the max number of screenshots",
                scrolling_number=scrolling_number,
                max_number=SettingsManager.get_settings().MAX_NUM_SCREENSHOTS,
            )
            scrolling_number = SettingsManager.get_settings().MAX_NUM_SCREENSHOTS

        # use spilt screenshot with lite mode, isntead of fullpage screenshot from playwright
        LOG.debug("Page is fully loaded, agent is about to generate the full page screenshot")
        start_time = time.time()
        skyvern_frame: SkyvernFrame | None = None
        x: int | None = None
        y: int | None = None
        deferred: _DeferredCancellation | None = None
        disarmed = False
        capture_timeout = asyncio.timeout_at(deadline)
        try:
            async with capture_timeout:
                skyvern_frame = await SkyvernFrame.create_instance(frame=page, engine_selection=engine_selection)
                try:
                    x, y = await skyvern_frame.get_scroll_x_y()
                    screenshots, positions = await _scrolling_screenshots_helper(
                        page=page,
                        mode=mode,
                        max_number=scrolling_number,
                        engine_selection=engine_selection,
                        partial_frames=partial_frames,
                        capture=capture,
                        before_capture=before_capture,
                        after_capture=after_capture,
                    )
                    # A returned capture's stitch is never cut short by this deadline; a failed one falls back under it.
                    if not capture_timeout.expired():
                        capture_timeout.reschedule(None)
                        disarmed = True
                    admission = _stitch_admission()
                    async with admission:
                        task = asyncio.current_task()
                        assert task is not None
                        deferred = _DeferredCancellation(task)
                        try:
                            img_data = await _stitch_screenshots_off_loop(screenshots, positions, deferred)
                            if file_path is not None:
                                with open(file_path, "wb") as f:
                                    f.write(img_data)
                        finally:
                            deferred.redeliver_soon()

                    end_time = time.time()
                    LOG.debug(
                        "Full page screenshot taking time",
                        screenshot_time=end_time - start_time,
                        file_path=file_path,
                    )
                    return img_data
                except ScreenshotTargetClosed:
                    # The fallback below captures the same page, so a closed target can only fail there too.
                    x = None
                    y = None
                    raise
                except CaptureHookFailed:
                    raise
                except Exception:
                    if disarmed:
                        capture_timeout.reschedule(deadline)
                    LOG.warning(
                        "Failed to take full page screenshot, fallback to use playwright full page screenshot",
                        exc_info=True,
                    )
                    x = None
                    y = None
                    return await _current_viewpoint_screenshot_helper(
                        page=page,
                        file_path=file_path,
                        timeout=timeout,
                        full_page=True,
                        engine_selection=engine_selection,
                        capture=capture,
                        before_capture=before_capture,
                        after_capture=after_capture,
                    )
        except TimeoutError:
            # Only this capture's own deadline may keep the captured viewports.
            if partial_frames is not None and not capture_timeout.expired():
                partial_frames.clear()
            raise
        finally:
            try:
                if skyvern_frame is not None and x is not None and y is not None:
                    # Courtesy restore of the pre-screenshot scroll position, kept outside the deadline block so a
                    # hung page here cannot discard captured bytes, but given only what remains of the same budget.
                    remaining = max(0.0, deadline - loop.time())
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(
                            min(remaining, SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS / 1000)
                        ):
                            await skyvern_frame.safe_scroll_to_x_y(x, y)
            finally:
                if deferred is not None:
                    await deferred.deliver_before_exit()

    @staticmethod
    @traced(name="skyvern.browser.split_screenshots")
    async def take_split_screenshots(
        page: Page,
        url: str | None = None,
        draw_boxes: bool = False,
        max_number: int = SettingsManager.get_settings().MAX_NUM_SCREENSHOTS,
        scroll: bool = True,
        engine_selection: BrowserEngineSelection | None = None,
    ) -> list[bytes]:
        if not scroll:
            return [
                await _current_viewpoint_screenshot_helper(
                    page=page,
                    mode=ScreenshotMode.DETAILED,
                    engine_selection=engine_selection,
                )
            ]

        screenshots, _ = await _scrolling_screenshots_helper(
            page=page,
            url=url,
            max_number=max_number,
            draw_boxes=draw_boxes,
            mode=ScreenshotMode.DETAILED,
            engine_selection=engine_selection,
        )
        return screenshots

    @classmethod
    async def create_instance(
        cls, frame: Page | Frame, engine_selection: BrowserEngineSelection | None = None
    ) -> SkyvernFrame:
        instance = cls(frame=frame, engine_selection=engine_selection)
        await cls.evaluate(frame=instance.frame, expression=JS_FUNCTION_DEFS, engine_selection=engine_selection)
        if SettingsManager.get_settings().ENABLE_EXP_ALL_TEXTUAL_ELEMENTS_INTERACTABLE:
            await instance.evaluate(
                frame=instance.frame,
                expression="() => window.GlobalEnableAllTextualElements = true",
                engine_selection=engine_selection,
            )
        return instance

    def __init__(self, frame: Page | Frame, engine_selection: BrowserEngineSelection | None = None) -> None:
        self.frame = frame
        # The logical run's pinned engine (None when the frame was created outside the per-run engine
        # seam), forwarded to every evaluate so navigation-context-loss recovery keys on THIS engine's
        # native error family; None preserves the exact stock-Playwright behavior.
        self.engine_selection = engine_selection

    def get_frame(self) -> Page | Frame:
        return self.frame

    @traced(name="skyvern.browser.get_content")
    async def get_content(self, timeout: float = PAGE_CONTENT_TIMEOUT) -> str:
        async with asyncio.timeout(timeout):
            return mask_otp_values_in_html(await read_html(self.frame, self.engine_selection))

    async def get_scroll_x_y(self) -> tuple[int, int]:
        js_script = with_dom_utils("() => getScrollXY()", ("getScrollXY",))
        return await self.evaluate(frame=self.frame, engine_selection=self.engine_selection, expression=js_script)

    async def get_open_aria_popup_trigger(self) -> dict | None:
        """Return structural details of an open ARIA popup trigger on this frame, or None.

        Fails open (returns None) on any evaluation error so screenshot-scroll policy keeps the
        current scrolling behavior rather than breaking the scrape/action loop. Detection
        semantics live in getOpenAriaPopupTrigger in domUtils.js.
        """
        try:
            result = await self.evaluate(
                frame=self.frame,
                expression=with_dom_utils("() => getOpenAriaPopupTrigger()", ("getOpenAriaPopupTrigger",)),
            )
        except Exception:
            LOG.warning(
                "Failed to detect open ARIA popup trigger; using default scrolling behavior",
                exc_info=True,
            )
            return None
        return result if isinstance(result, dict) else None

    async def get_scroll_width_and_height(self) -> tuple[int, int]:
        js_script = with_dom_utils("() => getScrollWidthAndHeight()", ("getScrollWidthAndHeight",))
        return await self.evaluate(frame=self.frame, engine_selection=self.engine_selection, expression=js_script)

    async def scroll_to_x_y(self, x: int, y: int) -> None:
        js_script = with_dom_utils("([x, y]) => scrollToXY(x, y)", ("scrollToXY",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[x, y]
        )

    async def safe_scroll_to_x_y(self, x: int, y: int) -> None:
        try:
            await self.scroll_to_x_y(x, y)
        except Exception:
            LOG.warning("Failed to scroll to x, y, ignore it", x=x, y=y, exc_info=True)

    async def scroll_into_view(self, element: ElementHandle) -> None:
        """Scroll all ancestor containers (including nested ones with overflow-y: auto)
        so that the element is centered in the viewport."""
        js_script = "(element) => element.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})"
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def scroll_to_element_bottom(self, element: ElementHandle, page_by_page: bool = False) -> None:
        js_script = with_dom_utils(
            "([element, page_by_page]) => scrollToElementBottom(element, page_by_page)", ("scrollToElementBottom",)
        )
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[element, page_by_page]
        )

    async def scroll_to_element_top(self, element: ElementHandle) -> None:
        js_script = with_dom_utils("(element) => scrollToElementTop(element)", ("scrollToElementTop",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def get_element_scroll_metrics(self, element: ElementHandle) -> ElementScrollMetrics:
        js_script = "(element) => [element.scrollTop, element.clientHeight, element.scrollHeight]"
        scroll_top, client_height, scroll_height = await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )
        return ElementScrollMetrics(
            scroll_top=scroll_top,
            client_height=client_height,
            scroll_height=scroll_height,
        )

    async def safe_get_element_scroll_metrics(self, element: ElementHandle) -> ElementScrollMetrics | None:
        try:
            return await self.get_element_scroll_metrics(element)
        except Exception:
            LOG.warning("Failed to read the element scroll metrics, ignore it", exc_info=True)
            return None

    async def parse_element_from_html(self, frame: str, element: ElementHandle, interactable: bool) -> dict:
        js_script = with_dom_utils(
            "async ([frame, element, interactable]) => await buildElementObject(frame, element, interactable)",
            ("buildElementObject",),
        )
        parsed = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            arg=[frame, element, interactable],
        )
        pop_destination_facts([parsed])
        return parsed

    async def get_element_scrollable(self, element: ElementHandle) -> bool:
        js_script = with_dom_utils("(element) => isScrollable(element)", ("isScrollable",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def get_element_visible(self, locator: Locator) -> bool:
        js_script = with_dom_utils(
            "(element) => isElementVisible(element) && !isHidden(element)", ("isElementVisible", "isHidden")
        )

        async def evaluate_expression() -> bool:
            if await locator.count() == 0:
                return False
            return await locator.evaluate(js_script)

        async def bootstrap_expression() -> Any:
            return await locator.evaluate(f"(element) => {{ {JS_FUNCTION_DEFS} }}")

        return await self._evaluate_expression(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            evaluate_expression=evaluate_expression,
            bootstrap_expression=bootstrap_expression,
            timeout_ms=SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        )

    async def get_disabled_from_style(self, element: ElementHandle) -> bool:
        js_script = with_dom_utils("(element) => checkDisabledFromStyle(element)", ("checkDisabledFromStyle",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def get_blocking_element_id(self, element: ElementHandle) -> tuple[str, bool]:
        js_script = with_dom_utils("(element) => getBlockElementUniqueID(element)", ("getBlockElementUniqueID",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def scroll_to_top(self, draw_boxes: bool, frame: str, frame_index: int) -> float:
        """
        Scroll to the top of the page and take a screenshot.
        :param drow_boxes: If True, draw bounding boxes around the elements.
        :param page: Page instance to take the screenshot from.
        :return: Screenshot of the page.
        """
        js_script = with_dom_utils(
            "async ([draw_boxes, frame, frame_index]) => await safeScrollToTop(draw_boxes, frame, frame_index)",
            ("safeScrollToTop",),
        )
        scroll_y_px = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
            arg=[draw_boxes, frame, frame_index],
        )
        if not isinstance(scroll_y_px, (int, float)):
            LOG.warning(
                "scroll_to_top returned non-numeric value, falling back to 0.0",
                scroll_y_px=scroll_y_px,
            )
            return 0.0
        return float(scroll_y_px)

    async def scroll_to_next_page(
        self, draw_boxes: bool, frame: str, frame_index: int, need_overlap: bool = True
    ) -> float:
        """
        Scroll to the next page and take a screenshot.
        :param drow_boxes: If True, draw bounding boxes around the elements.
        :param page: Page instance to take the screenshot from.
        :return: Screenshot of the page.
        """
        js_script = with_dom_utils(
            "async ([draw_boxes, frame, frame_index, need_overlap]) => await scrollToNextPage(draw_boxes, frame, frame_index, need_overlap)",
            ("scrollToNextPage",),
        )
        scroll_y_px = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
            arg=[draw_boxes, frame, frame_index, need_overlap],
        )
        if not isinstance(scroll_y_px, (int, float)):
            LOG.warning(
                "scroll_to_next_page returned non-numeric value, falling back to 0.0",
                scroll_y_px=scroll_y_px,
            )
            return 0.0
        return float(scroll_y_px)

    async def remove_bounding_boxes(self) -> None:
        """
        Remove the bounding boxes from the page.
        :param page: Page instance to remove the bounding boxes from.
        """
        js_script = with_dom_utils("() => removeBoundingBoxes()", ("removeBoundingBoxes",))
        await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
        )

    async def build_elements_and_draw_bounding_boxes(self, frame: str, frame_index: int) -> None:
        js_script = with_dom_utils(
            "async ([frame, frame_index]) => await buildElementsAndDrawBoundingBoxes(frame, frame_index)",
            ("buildElementsAndDrawBoundingBoxes",),
        )
        await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
            arg=[frame, frame_index],
        )

    async def is_window_scrollable(self) -> bool:
        js_script = with_dom_utils("() => isWindowScrollable()", ("isWindowScrollable",))
        return await self.evaluate(frame=self.frame, engine_selection=self.engine_selection, expression=js_script)

    async def is_parent(self, parent: ElementHandle, child: ElementHandle) -> bool:
        js_script = with_dom_utils("([parent, child]) => isParent(parent, child)", ("isParent",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[parent, child]
        )

    async def is_sibling(self, el1: ElementHandle, el2: ElementHandle) -> bool:
        js_script = with_dom_utils("([el1, el2]) => isSibling(el1, el2)", ("isSibling",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[el1, el2]
        )

    async def has_ASP_client_control(self) -> bool:
        js_script = with_dom_utils("() => hasASPClientControl()", ("hasASPClientControl",))
        return await self.evaluate(frame=self.frame, engine_selection=self.engine_selection, expression=js_script)

    async def click_element_in_javascript(self, element: ElementHandle) -> None:
        return await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=_JS_CLICK_EVENT_SEQUENCE_JS,
            arg=element,
        )

    async def read_autocomplete_option_identity(self, element: ElementHandle) -> dict[str, Any] | None:
        js_script = r"""
        (node) => {
            const normalize = (value) => (value ?? "").replace(/\s+/g, " ").trim();
            const attrs = node.getAttributeNames
                ? Object.fromEntries(node.getAttributeNames().map((name) => [name, node.getAttribute(name)]))
                : {};
            const label = normalize(
                node.textContent ||
                attrs["aria-label"] ||
                attrs.title ||
                attrs["data-value"] ||
                attrs.value
            );
            const parent = node.parentElement;
            const optionNodes = parent
                ? Array.from(parent.children).filter((element) => {
                    const role = (element.getAttribute("role") || "").toLowerCase();
                    const tag = element.tagName.toLowerCase();
                    return role === "option" || tag === "li" || element.hasAttribute("data-value");
                })
                : [];
            return { index: optionNodes.indexOf(node), label };
        }
        """
        identity = await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )
        return identity if isinstance(identity, dict) else None

    async def remove_target_attr(self, element: ElementHandle) -> None:
        js_script = "(element) => element.removeAttribute('target')"
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=element
        )

    async def get_select_options(self, element: ElementHandle) -> tuple[list, str]:
        js_script = with_dom_utils("([element]) => getSelectOptions(element)", ("getSelectOptions",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[element]
        )

    async def get_element_dom_depth(self, element: ElementHandle) -> int:
        js_script = with_dom_utils("([element]) => getElementDomDepth(element)", ("getElementDomDepth",))
        return await self.evaluate(
            frame=self.frame, engine_selection=self.engine_selection, expression=js_script, arg=[element]
        )

    async def remove_all_unique_ids(self) -> None:
        js_script = with_dom_utils("() => removeAllUniqueIds()", ("removeAllUniqueIds",))
        await self.evaluate(frame=self.frame, engine_selection=self.engine_selection, expression=js_script)

    async def _set_enriched_element_tree_flag(
        self,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_ACTION_TIMEOUT_MS,
        *,
        deadline: float | None = None,
    ) -> None:
        context = skyvern_context.current()
        enriched_enabled = bool(context and context.enriched_tree_enabled())
        await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression="([enabled]) => { window.GlobalEnableEnrichedElementTree = enabled; }",
            arg=[enriched_enabled],
            timeout_ms=timeout_ms,
            deadline=deadline,
        )

    @traced(name="skyvern.browser.element_tree_from_body")
    async def build_tree_from_body(
        self,
        frame_name: str | None,
        frame_index: int,
        must_included_tags: list[str] | None = None,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
        *,
        flutter_state: FlutterSemanticsState | None = None,
    ) -> tuple[list[dict], list[dict], dict[str, dict]]:
        must_included_tags = must_included_tags or []
        # Capture is flag-gated so a disabled-mode build does no destination-fact work on any page
        # that has not interposed on the builder global; a page that has can still force the flag,
        # and the per-build budget in domUtils is what bounds that. The strip below stays
        # unconditional: it is protection against a hostile wrapper injecting the key, not capture
        # cost.
        capture_destination_facts = policy_observation_enabled()
        build_call = "await buildTreeFromBody(frame_name, frame_index, must_included_tags, capture_destination_facts)"
        if flutter_state is not None:
            # Read in the same evaluate as the tree, so knowing whether the page is a Flutter app costs no round trip.
            build_call = (
                f"((tree) => Array.isArray(tree) ? [tree[0], tree[1], {FLUTTER_STATE_JS}] : tree)({build_call})"
            )
        js_script = with_dom_utils(
            f"async ([frame_name, frame_index, must_included_tags, capture_destination_facts]) => {build_call}",
            ("buildTreeFromBody",),
        )

        def split_flutter_state(result: Any) -> Any:
            if flutter_state is not None and isinstance(result, (list, tuple)) and len(result) == 3:
                flutter_state.record(result[2])
                return result[:2]
            return result

        # One monotonic budget across the flag write, both build attempts and the re-injection
        # between them -- as _evaluate_with_navigation_recovery does -- so the retry cannot double
        # what a stuck frame costs. A step that starts with nothing left times out immediately,
        # which is the SkyvernPageAnalysisTimeout the un-retried build already raised.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000

        def remaining_ms() -> float:
            return max(0.0, (deadline - loop.time()) * 1000)

        async def build() -> Any:
            await self._set_enriched_element_tree_flag(timeout_ms=remaining_ms(), deadline=deadline)
            return await self.evaluate(
                frame=self.frame,
                engine_selection=self.engine_selection,
                expression=js_script,
                timeout_ms=remaining_ms(),
                arg=[frame_name, frame_index, must_included_tags, capture_destination_facts],
                deadline=deadline,
            )

        tree = _as_element_tree_pair(split_flutter_state(await build()))
        if tree is None:
            # Re-bootstrap once for a malformed tree result; missing helpers are prepared before build().
            LOG.warning(
                "Element tree builder returned no tree, re-injecting domUtils.js and retrying",
                url=redact_url_secrets(self.frame.url),
            )
            await self.evaluate(
                frame=self.frame,
                engine_selection=self.engine_selection,
                expression=JS_FUNCTION_DEFS,
                timeout_ms=remaining_ms(),
                deadline=deadline,
            )
            retried = split_flutter_state(await build())
            tree = _as_element_tree_pair(retried)
            if tree is None:
                raise ElementTreeBuildFailed(returned=_describe_non_pair(retried))

        elements, element_tree = tree
        destinations = pop_destination_facts(elements)
        destinations.update(pop_destination_facts(element_tree))
        return elements, element_tree, destinations

    @traced(name="skyvern.browser.incremental_element_tree")
    async def get_incremental_element_tree(
        self,
        wait_until_finished: bool = True,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
    ) -> tuple[list[dict], list[dict]]:
        await self._set_enriched_element_tree_flag()
        js_script = with_dom_utils(
            "async ([wait_until_finished]) => await getIncrementElements(wait_until_finished)",
            ("getIncrementElements",),
        )
        result = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=timeout_ms,
            arg=[wait_until_finished],
        )
        # No re-injection retry here, unlike build_tree_from_body: that one rebuilds from the live
        # DOM so a fresh JS world still answers correctly, while this one reports mutations an
        # earlier startGlobalIncrementalObserver accumulated, and a world that lost them answers
        # [[], []] -- "nothing appeared" -- rather than raising. A world that still has them
        # re-answers identically, so the retry buys nothing either way.
        tree = _as_element_tree_pair(result)
        if tree is None:
            raise ElementTreeBuildFailed(returned=_describe_non_pair(result))
        elements, element_tree = tree
        pop_destination_facts(elements)
        pop_destination_facts(element_tree)
        return elements, element_tree

    @traced(name="skyvern.browser.element_tree_from_element")
    async def build_tree_from_element(
        self,
        starter: ElementHandle,
        frame: str,
        full_tree: bool = False,
        timeout_ms: float = SettingsManager.get_settings().BROWSER_SCRAPING_BUILDING_ELEMENT_TREE_TIMEOUT_MS,
    ) -> tuple[list[dict], list[dict]]:
        await self._set_enriched_element_tree_flag()
        js_script = with_dom_utils(
            "async ([starter, frame, full_tree]) => await buildElementTree(starter, frame, full_tree)",
            ("buildElementTree",),
        )
        result = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=js_script,
            timeout_ms=timeout_ms,
            arg=[starter, frame, full_tree],
        )
        tree = _as_element_tree_pair(result)
        if tree is None:
            raise ElementTreeBuildFailed(returned=_describe_non_pair(result))
        elements, element_tree = tree
        pop_destination_facts(elements)
        pop_destination_facts(element_tree)
        return elements, element_tree

    @traced(name="skyvern.browser.wait_for_animation")
    async def safe_wait_for_animation_end(
        self,
        before_wait_sec: float = 0,
        timeout_ms: float = 3000,
        caller: str = "unknown",
    ) -> None:
        # Fast finished-quickly path vs timeout/error paths that burn the full
        # timeout budget — the 124x p95/p50 ratio in production traces.
        _span = otel_trace.get_current_span()
        _span.set_attribute("before_wait_sec", before_wait_sec)
        _span.set_attribute("timeout_ms", timeout_ms)
        _span.set_attribute("caller", caller)
        try:
            await asyncio.sleep(before_wait_sec)
            await self.frame.wait_for_load_state("load", timeout=timeout_ms)
            await self.wait_for_animation_end(timeout_ms=timeout_ms)
            _span.set_attribute("animation_result", "finished")
        except Exception as exc:
            if _is_readiness_timeout(exc, self.engine_selection):
                _span.set_attribute("animation_result", "timeout")
                LOG.debug("Timed out waiting for animation end, but ignore it", exc_info=True)
                return
            _span.set_attribute("animation_result", "error")
            LOG.debug("Failed to wait for animation end, but ignore it", exc_info=True)
            return

    async def wait_for_animation_end(self, timeout_ms: float = 3000) -> None:
        async with asyncio.timeout(timeout_ms / 1000):
            while True:
                is_finished = await self.evaluate(
                    frame=self.frame,
                    engine_selection=self.engine_selection,
                    expression=with_dom_utils("() => isAnimationFinished()", ("isAnimationFinished",)),
                    timeout_ms=timeout_ms,
                )
                if is_finished:
                    return
                await asyncio.sleep(0.1)

    async def wait_for_agent_readiness(
        self, *, enhanced: bool, animation_caller: str, deadline: float | None = None
    ) -> None:
        if not enhanced:
            await self.safe_wait_for_animation_end(caller=animation_caller)
            return
        await self.wait_for_page_ready(
            network_idle_timeout_ms=readiness_settings.PAGE_READY_NETWORK_IDLE_TIMEOUT_MS,
            loading_indicator_timeout_ms=readiness_settings.PAGE_READY_LOADING_INDICATOR_TIMEOUT_MS,
            dom_stable_ms=readiness_settings.PAGE_READY_DOM_STABLE_MS,
            dom_stability_timeout_ms=readiness_settings.PAGE_READY_DOM_STABILITY_TIMEOUT_MS,
            deadline=deadline,
        )

    @traced(name="skyvern.browser.page_ready", role="wrapper")
    async def wait_for_page_ready(
        self,
        network_idle_timeout_ms: float = 3000,
        loading_indicator_timeout_ms: float = 5000,
        dom_stable_ms: float = 300,
        dom_stability_timeout_ms: float = 3000,
        *,
        deadline: float | None = None,
    ) -> None:
        """
        Wait for page to be ready for interaction by checking multiple signals:
        1. Loading indicators gone (spinners, skeletons, progress bars) - highest timeout first
        2. Network idle (no pending requests for 500ms)
        3. DOM stability (no significant mutations for dom_stable_ms)

        Checks are ordered by timeout (highest first) so the longest timeout
        acts as the primary upper bound when checks complete early.

        This is designed for cached action execution to ensure the page is ready
        before attempting to interact with elements.
        """
        _tracer = otel_trace.get_tracer("skyvern")

        # 1. Wait for loading indicators to disappear (longest timeout first)
        loading_indicator_result = "success"
        loading_observation = LoadingIndicatorObservation()
        with traced_span(_tracer, "skyvern.browser.page_ready.loading_indicators") as _li_span:
            apply_context_attrs(_li_span)
            _li_span.set_attribute("timeout_ms", loading_indicator_timeout_ms)
            try:
                await self._wait_for_loading_indicators_gone(
                    timeout_ms=loading_indicator_timeout_ms, observation=loading_observation
                )
            except Exception as exc:
                if _is_readiness_timeout(exc, self.engine_selection):
                    loading_indicator_result = "timeout"
                    LOG.info(
                        "Loading indicator timeout - some indicators may still be present, proceeding",
                        sampling=True,
                        **_loading_indicator_span_fields(loading_observation),
                    )
                else:
                    loading_indicator_result = "error"
                    LOG.warning("Failed to check loading indicators, proceeding", exc_info=True)
            finally:
                _li_span.set_attribute("result", loading_indicator_result)
                with contained_effect("emit loading indicator telemetry"):
                    for _attr_key, _attr_value in _loading_indicator_span_fields(loading_observation).items():
                        _li_span.set_attribute(_attr_key, _attr_value)

        # 2. Wait for network idle (with short timeout - some pages never go idle)
        network_idle_result = "success"
        with traced_span(_tracer, "skyvern.browser.page_ready.network_idle") as _ni_span:
            apply_context_attrs(_ni_span)
            _ni_span.set_attribute("timeout_ms", network_idle_timeout_ms)
            try:
                await self.frame.wait_for_load_state("networkidle", timeout=network_idle_timeout_ms)
            except Exception as exc:
                if _is_readiness_timeout(exc, self.engine_selection):
                    network_idle_result = "timeout"
                    LOG.info("Network idle timeout - page may have constant activity, proceeding", sampling=True)
                else:
                    network_idle_result = "error"
                    LOG.warning("Failed to check network idle, proceeding", exc_info=True)
            finally:
                _ni_span.set_attribute("result", network_idle_result)

        # 3. Wait for DOM to stabilize
        dom_stability_result = "success"
        with traced_span(_tracer, "skyvern.browser.page_ready.dom_stability") as _ds_span:
            apply_context_attrs(_ds_span)
            _ds_span.set_attribute("timeout_ms", dom_stability_timeout_ms)
            _ds_span.set_attribute("stable_ms", dom_stable_ms)
            try:
                budget_ms = dom_stability_timeout_ms
                if deadline is not None:
                    budget_ms = min(budget_ms, (deadline - asyncio.get_running_loop().time()) * 1000)
                if budget_ms <= 0:
                    raise TimeoutError
                await self._wait_for_dom_stable(stable_ms=dom_stable_ms, timeout_ms=budget_ms)
            except Exception as exc:
                if _is_readiness_timeout(exc, self.engine_selection):
                    dom_stability_result = "timeout"
                    LOG.warning("DOM stability timeout - DOM may still be changing, proceeding")
                else:
                    dom_stability_result = "error"
                    LOG.warning("Failed to check DOM stability, proceeding", exc_info=True)
            finally:
                _ds_span.set_attribute("result", dom_stability_result)

    async def _wait_for_loading_indicators_gone(
        self, timeout_ms: float = 5000, observation: LoadingIndicatorObservation | None = None
    ) -> None:
        """
        Wait for common loading indicators to disappear from the page.
        Checks for spinners, skeletons, progress bars, and loading overlays.

        Raise semantics are unchanged: ``asyncio.TimeoutError`` on expiry, evaluate errors propagate.
        When ``observation`` is supplied it is mutated in place each poll for telemetry; readiness
        behavior (cadence, visibility test, truthiness) is identical whether or not it is passed.
        """
        async with asyncio.timeout(timeout_ms / 1000):
            while True:
                loading_indicator = await self.evaluate(
                    frame=self.frame,
                    engine_selection=self.engine_selection,
                    expression=LOADING_INDICATOR_PROBE_JS,
                    arg=timeout_ms,
                    timeout_ms=timeout_ms,
                )
                if observation is not None:
                    observation.poll_count += 1
                if not loading_indicator:
                    if observation is not None and loading_indicator is False:
                        observation.skipped = True
                    LOG.debug("No loading indicators detected")
                    return
                if observation is not None:
                    _record_loading_observation(observation, loading_indicator)
                await asyncio.sleep(0.1)

    async def _wait_for_dom_stable(self, stable_ms: float = 300, timeout_ms: float = 3000) -> None:
        """
        Wait for DOM to stabilize (no significant mutations for stable_ms milliseconds).
        Uses MutationObserver to detect DOM changes.
        """
        dom_stability_js = f"""
        () => new Promise((resolve) => {{
            let lastMutationTime = Date.now();
            let checkTimer;
            let expiryTimer;

            const finish = (stable) => {{
                observer.disconnect();
                clearTimeout(checkTimer);
                clearTimeout(expiryTimer);
                resolve(stable);
            }};

            const observer = new MutationObserver((mutations) => {{
                // Filter out insignificant mutations (attribute changes on non-visible elements)
                const significantMutations = mutations.filter(m => {{
                    if (m.type === 'childList') return true;
                    if (m.type === 'characterData') return true;
                    if (m.type === 'attributes') {{
                        const el = m.target;
                        if (el.nodeType !== 1) return false;
                        const rect = el.getBoundingClientRect();
                        // Only count attribute changes on visible elements
                        return rect.width > 0 && rect.height > 0;
                    }}
                    return false;
                }});

                if (significantMutations.length > 0) {{
                    lastMutationTime = Date.now();
                }}
            }});

            observer.observe(document.body, {{
                childList: true,
                subtree: true,
                attributes: true,
                characterData: true,
            }});

            const checkStability = () => {{
                const timeSinceLastMutation = Date.now() - lastMutationTime;
                if (timeSinceLastMutation >= {stable_ms}) {{
                    finish(true);
                }} else {{
                    checkTimer = setTimeout(checkStability, 50);
                }}
            }};

            expiryTimer = setTimeout(() => finish(false), {timeout_ms});
            // Start checking after a brief delay to catch initial mutations
            checkTimer = setTimeout(checkStability, 50);
        }})
        """

        stable = await self.evaluate(
            frame=self.frame,
            engine_selection=self.engine_selection,
            expression=dom_stability_js,
            timeout_ms=timeout_ms,
        )
        if stable is False:
            raise TimeoutError
