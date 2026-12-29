from __future__ import annotations

import asyncio
import copy
import typing
from contextlib import suppress
from enum import StrEnum
from random import uniform
from urllib.parse import urljoin, urlparse

import structlog
from playwright.async_api import (
    ElementHandle,
    FloatRect,
    Frame,
    FrameLocator,
    Locator,
    Page,
    Response,
)

from skyvern.config import settings
from skyvern.constants import SKYVERN_ID_ATTR
from skyvern.exceptions import (
    BlockedHost,
    ElementIsNotLabel,
    ElementOutOfCurrentViewport,
    FailToOpenLink,
    FrameChainLoop,
    InteractWithDisabledElement,
    InvalidElementForTextInput,
    MissingElement,
    MissingElementDict,
    MissingElementInCSSMap,
    MissingElementInIframe,
    MultipleElementsFound,
    NoElementBoudingBox,
    NoneFrameError,
    SkyvernException,
    SkyvernPageAnalysisTimeout,
)
from skyvern.experimentation.wait_utils import get_or_create_wait_config, get_wait_time, scroll_into_view_wait
from skyvern.forge.sdk.event.factory import EventStrategyFactory
from skyvern.utils.url_validators import validate_fetch_url
from skyvern.webeye.action_deadline import bounded_lookup_call
from skyvern.webeye.actions import handler_utils
from skyvern.webeye.browser_driver_errors import (
    is_driver_error,
    is_engine_timeout_error,
    is_post_dispatch_click_timeout,
)
from skyvern.webeye.browser_engine import BrowserEngineSelection
from skyvern.webeye.dom_inspection import (
    read_locator_accepts_text_fill,
    read_locator_is_content_editable,
    read_locator_tag_name,
    read_resolved_anchor_href,
    read_whether_link_or_button,
)
from skyvern.webeye.navigation import explain_refused_redirect, revalidate_redirect_chain
from skyvern.webeye.redacted_screen_mask import cover_typed_redacted_values
from skyvern.webeye.scraper.scraped_page import ScrapedPage, json_to_html
from skyvern.webeye.scraper.scraper import IncrementalScrapePage, trim_element
from skyvern.webeye.typed_logins import before_typing, record_typed_login
from skyvern.webeye.utils.page import SECRET_VISUAL_MASK_SCRIPT, SkyvernFrame

LOG = structlog.get_logger()
COMMON_INPUT_TAGS = {"input", "textarea", "select"}
# A generous iframe nesting bound; real nesting depth is not measured.
MAX_FRAME_CHAIN_DEPTH = 32


def is_incompatible_text_input_error(exc: BaseException) -> bool:
    # Playwright raises "Element is not an <input>, <textarea> or [contenteditable] element"
    # from fill()/clear() when the resolved node can't accept text (button, link, span,
    # dialog/container, iframe). The static tag_name can disagree with the live node after
    # a re-render, so callers relying on the tag alone still reach these APIs.
    #
    # It raises `Input of type "{type}" cannot be filled` for the other shape: the tag IS an
    # input, so a tag-only check like supports_text_input() lets it through, but the type
    # (checkbox, radio, file...) is not fillable. Both mean the live node cannot accept text.
    message = str(exc).lower()
    return "is not an" in message or "cannot be filled" in message


def is_element_detached_error(exc: BaseException) -> bool:
    # "Element is not attached to the DOM" (ElementHandle ops on a replaced node), "Frame was
    # detached" (ops routed through a frame that navigated or was removed) and "Frame has been
    # detached" (frame_element() on such a frame) all mean the target no longer exists in the live page.
    message = str(exc).lower()
    return (
        "not attached to the dom" in message or "frame was detached" in message or "frame has been detached" in message
    )


def is_engine_error(exc: BaseException, engine_selection: BrowserEngineSelection | None = None) -> bool:
    """Whether ``exc`` is a driver-family error from THIS run's engine. Routes through the per-run
    selection when one is pinned so a non-Playwright engine's natives are recognised; falls back to
    every installed Playwright-family driver's identity when no engine is pinned (callers built outside
    the per-run engine seam). A foreign engine's native error is rejected either way."""
    return engine_selection.is_engine_error(exc) if engine_selection is not None else is_driver_error(exc)


def is_pointer_interception_error(exc: BaseException) -> bool:
    """A Playwright actionability failure whose message names another element receiving the pointer
    (``intercepts pointer events`` / ``intercepted by another element``). This is the repo's existing
    interception signature idiom. It deliberately does NOT match detached / not-stable / not-visible /
    disabled failures, which must retain the normal coordinate/JS fallback chain."""
    message = str(exc).lower()
    return "intercepts pointer events" in message or "intercepted by another element" in message


# Return candidate text from the actual hit path only when the hit's boundary-child branch is the
# adjacent preceding element sibling of the option's branch (the captured visible-label / option layout).
# The boundary text is excluded so a broad container or a same-text following blocker cannot qualify.
_POINTER_INTERCEPTOR_LOCAL_TEXT_JS = """(element) => {
  const rect = element.getBoundingClientRect();
  if (!rect || !Number.isFinite(rect.left) || !Number.isFinite(rect.top)
      || rect.width <= 0 || rect.height <= 0) return [];
  const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  if (!hit || hit === element || element.contains(hit)) return [];
  let boundary = null;
  let node = element.parentElement;
  for (let depth = 0; depth < 2 && node; depth++) {
    if (node === document.documentElement || node === document.body) break;
    const tag = (node.tagName || "").toLowerCase();
    if (tag === "html" || tag === "body") break;
    if (node.contains(hit)) {
      boundary = node;
      break;
    }
    node = node.parentElement;
  }
  if (!boundary) return [];
  let hitBranch = hit;
  while (hitBranch && hitBranch.parentElement !== boundary) hitBranch = hitBranch.parentElement;
  let targetBranch = element;
  while (targetBranch && targetBranch.parentElement !== boundary) targetBranch = targetBranch.parentElement;
  if (!hitBranch || !targetBranch || hitBranch === targetBranch
      || hitBranch.nextElementSibling !== targetBranch) return [];
  const texts = [];
  node = hit;
  for (let depth = 0; node && node !== boundary && depth < 8; depth++) {
    texts.push(typeof node.innerText === "string" ? node.innerText : node.textContent || "");
    node = node.parentElement;
  }
  return node === boundary ? texts : [];
}"""


async def resolve_locator(
    scrape_page: ScrapedPage,
    page: Page,
    frame: str,
    css: str,
    engine_selection: BrowserEngineSelection | None = None,
) -> tuple[Locator, Page | Frame]:
    iframe_path: list[str] = []

    while frame != "main.frame":
        # A chain can still loop when an iframe element is missing from the scraped elements and a descendant
        # frame holds an element with that iframe's id. This loop never awaits, so a cycle would block the event loop.
        if frame in iframe_path or len(iframe_path) >= MAX_FRAME_CHAIN_DEPTH:
            LOG.warning(
                "Frame chain of the scraped element loops or exceeds the depth cap",
                frame_chain=[*iframe_path, frame],
                repeated_frame=frame in iframe_path,
                max_depth=MAX_FRAME_CHAIN_DEPTH,
            )
            raise FrameChainLoop(frame_id=frame)
        iframe_path.append(frame)

        frame_element = scrape_page.id_to_element_dict.get(frame)
        if frame_element is None:
            raise MissingElement(element_id=frame)

        parent_frame = frame_element.get("frame")
        if not parent_frame:
            raise SkyvernException(f"element without frame: {frame_element}")

        frame = parent_frame

    current_page: Page | FrameLocator = page
    current_frame: Page | Frame = page

    while len(iframe_path) > 0:
        child_frame = iframe_path.pop()

        frame_locator_query = f"[{SKYVERN_ID_ATTR}='{child_frame}']"
        frame_handler = await bounded_lookup_call(lambda: current_frame.query_selector(frame_locator_query))
        if frame_handler is None:
            raise NoneFrameError(frame_id=child_frame)

        try:
            content_frame = await bounded_lookup_call(frame_handler.content_frame)
        except Exception as exc:
            if not is_engine_error(exc, engine_selection) or not is_element_detached_error(exc):
                raise
            # The iframe node detached between query_selector and content_frame (page
            # mutation). Re-query once for a fresh handle; if it is gone or detaches
            # again, classify as a missing element instead of leaking the raw error.
            frame_handler = await bounded_lookup_call(lambda: current_frame.query_selector(frame_locator_query))
            if frame_handler is None:
                raise MissingElement(element_id=child_frame) from exc
            try:
                content_frame = await bounded_lookup_call(frame_handler.content_frame)
            except Exception as retry_exc:
                if not is_engine_error(retry_exc, engine_selection) or not is_element_detached_error(retry_exc):
                    raise
                raise MissingElement(element_id=child_frame) from retry_exc
        if content_frame is None:
            raise NoneFrameError(frame_id=child_frame)
        current_frame = content_frame

        current_page = current_page.frame_locator(f"[{SKYVERN_ID_ATTR}='{child_frame}']")

    return current_page.locator(css), current_frame


class InteractiveElement(StrEnum):
    A = "a"
    INPUT = "input"
    SELECT = "select"
    BUTTON = "button"


SELECTABLE_ELEMENT = [InteractiveElement.INPUT, InteractiveElement.SELECT]
RAW_INPUT_TYPE_VALUE = ["number", "url", "tel", "email", "username", "password"]
RAW_INPUT_NAME_VALUE = ["name", "email", "username", "password", "phone"]


class SkyvernOptionType(typing.TypedDict):
    optionIndex: int
    text: str
    value: str


class SkyvernElement:
    """
    SkyvernElement is a python interface to interact with js elements built during the scarping.
    When you try to interact with these elements by python, you are supposed to use this class as an interface.
    """

    # TODO: support to create SkyvernElement from incremental page by xpath
    @classmethod
    async def create_from_incremental(cls, incre_page: IncrementalScrapePage, element_id: str) -> SkyvernElement:
        element_dict = incre_page.id_to_element_dict.get(element_id)
        if element_dict is None:
            raise MissingElementDict(element_id)

        css_selector = incre_page.id_to_css_dict.get(element_id)
        if not css_selector:
            raise MissingElementInCSSMap(element_id)

        frame = incre_page.skyvern_frame.get_frame()
        locator = frame.locator(css_selector)

        num_elements = await bounded_lookup_call(locator.count)
        if num_elements < 1:
            LOG.debug("No elements found with css. Validation failed.", css=css_selector, element_id=element_id)
            raise MissingElement(selector=css_selector, element_id=element_id)

        elif num_elements > 1:
            LOG.debug(
                "Multiple elements found with css. Expected 1. Validation failed.",
                num_elements=num_elements,
                selector=css_selector,
                element_id=element_id,
            )
            raise MultipleElementsFound(num=num_elements, selector=css_selector, element_id=element_id)

        return cls(locator, frame, element_dict, engine_selection=incre_page.engine_selection)

    def __init__(
        self,
        locator: Locator,
        frame: Page | Frame,
        static_element: dict,
        hash_value: str = "",
        engine_selection: BrowserEngineSelection | None = None,
    ) -> None:
        self.__static_element = static_element
        self.__frame = frame
        self.locator = locator
        self.hash_value = hash_value
        # THIS run's pinned engine, so the element's error catches classify driver-native errors against
        # the selected engine; None (default) preserves the stock Playwright identity.
        self._engine_selection = engine_selection
        self._id_cache = static_element.get("id", "")
        self._tag_name = static_element.get("tagName", "")
        self._selectable = static_element.get("isSelectable", False)
        self._hover_only = static_element.get("hoverOnly", False)
        self._frame_id = static_element.get("frame", "")
        self._attributes = static_element.get("attributes", {})
        self._rect: FloatRect | None = None

    def __repr__(self) -> str:
        return f"SkyvernElement(id={self.__static_element.get('id')}, tagName={self.__static_element.get('tagName')})"

    def build_HTML(self, need_trim_element: bool = True, need_skyvern_attrs: bool = True) -> str:
        element_dict = self.get_element_dict()
        if need_trim_element:
            element_dict = trim_element(copy.deepcopy(element_dict))

        return json_to_html(element_dict, need_skyvern_attrs)

    async def is_auto_completion_input(self) -> bool:
        tag_name = self.get_tag_name()
        if tag_name != InteractiveElement.INPUT:
            return False

        data_bind: str | None = await self.get_attr("data-x-bind")
        if data_bind and "autocomplete" in data_bind.lower():
            return True

        autocomplete: str | None = await self.get_attr("aria-autocomplete")
        if autocomplete and autocomplete.lower() == "list":
            return True

        class_name: str | None = await self.get_attr("class")
        if class_name and "autocomplete-input" in class_name.lower():
            return True

        # Tag inputs where typing surfaces a suggestion list to select from
        if class_name:
            cl = class_name.lower()
            if "skillset" in cl or "tagsinput" in cl:
                return True

        return False

    async def is_custom_option(self) -> bool:
        return self.get_tag_name() == "li" or await self.get_attr("role", mode="static") == "option"

    async def is_checkbox(self) -> bool:
        tag_name = self.get_tag_name()
        if tag_name != "input":
            return False

        button_type = await self.get_attr("type")
        return button_type == "checkbox"

    async def is_radio(self) -> bool:
        tag_name = self.get_tag_name()
        if tag_name != "input":
            return False

        button_type = await self.get_attr("type")
        return button_type == "radio"

    async def is_checked(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool | None:
        # Live checked state via the DOM property; None when it can't be read
        # (e.g. the element detached after navigation). Never raises.
        try:
            return await self.get_locator().is_checked(timeout=timeout)
        except Exception:
            return None

    async def is_btn_input(self) -> bool:
        tag_name = self.get_tag_name()
        if tag_name != InteractiveElement.INPUT:
            return False

        input_type = await self.get_attr("type")
        return input_type == "button"

    async def is_raw_input(self) -> bool:
        if self.get_tag_name() != InteractiveElement.INPUT:
            return False

        if await self.is_spinbtn_input():
            return True

        input_type = str(await self.get_attr("type"))
        if input_type.lower() in RAW_INPUT_TYPE_VALUE:
            return True

        name = str(await self.get_attr("name"))
        if name.lower() in RAW_INPUT_NAME_VALUE:
            return True

        # if input has these attrs, it expects user to type and input sth
        if await self.get_attr("min") or await self.get_attr("max") or await self.get_attr("step"):
            return True

        # maxlength=6 or maxlength=1 usually means it's an OTP input field
        # already consider type="tel" or type="number" as raw_input in the previous logic, so need to confirm it for the OTP field
        max_length = str(await self.get_attr("maxlength", mode="static"))
        if input_type.lower() == "text" and max_length in ["1", "6"]:
            return True

        return False

    async def is_spinbtn_input(self) -> bool:
        """
        confirm the element is:
        1. <input> element
        2. role=spinbutton

        Usage of <input role="spinbutton">, https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA/Roles/spinbutton_role
        """
        if self.get_tag_name() != InteractiveElement.INPUT:
            return False

        if await self.get_attr("role") == "spinbutton":
            return True

        return False

    async def is_file_input(self) -> bool:
        return self.get_tag_name() == InteractiveElement.INPUT and await self.get_attr("type") == "file"

    async def is_explicit_submit(self) -> bool:
        """Exact ``button[type=submit]`` / ``input[type=submit]`` from static scrape metadata.

        Strict positive raw-attribute allowlist: only these two tag+type pairs
        qualify, matched ASCII case-insensitively with no whitespace trimming. A
        padded, empty, missing, or non-string ``type`` never qualifies because the
        match is exact, and role=button, tag alone, and visible text are never
        inferred. Any read failure returns False so callers fail closed onto the
        default path.
        """
        try:
            tag_name = self.get_tag_name()
            type_attr = await self.get_attr("type", mode="static")
        except Exception:
            LOG.debug("is_explicit_submit read failed; treating as non-submit", element_id=self.get_id())
            return False
        if not isinstance(tag_name, str) or tag_name.lower() not in ("button", "input"):
            return False
        if not isinstance(type_attr, str):
            return False
        return type_attr.lower() == "submit"

    def is_interactable(self) -> bool:
        return self.__static_element.get("interactable", False)

    @staticmethod
    def _disabled_attrs_indicate_disabled(attrs: dict) -> bool:
        for key in ("disabled", "aria-disabled"):
            val = attrs.get(key)
            if val is None:
                continue
            if isinstance(val, bool):
                if val is True:
                    return True
            elif isinstance(val, str):
                if val.lower() != "false":
                    return True
        return False

    async def is_disabled(self, dynamic: bool = False) -> bool:
        disabled_attr: bool | str | None = None
        aria_disabled_attr: bool | str | None = None
        style_disabled: bool = False

        mode: typing.Literal["auto", "dynamic"] = "dynamic" if dynamic else "auto"
        try:
            disabled_attr = await self.get_attr("disabled", mode=mode)
            aria_disabled_attr = await self.get_attr("aria-disabled", mode=mode)
            skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
            style_disabled = await skyvern_frame.get_disabled_from_style(await self.get_element_handler())

        except Exception:
            # Preserve existing fail-open behavior when disabled attributes cannot be read.
            LOG.exception(
                "Failed to get the disabled attribute",
                element=self.__static_element,
                element_id=self.get_id(),
            )

        return (
            self._disabled_attrs_indicate_disabled(
                {
                    "disabled": disabled_attr,
                    "aria-disabled": aria_disabled_attr,
                }
            )
            or style_disabled
        )

    async def wait_until_enabled(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout / 1000

        while await self.is_disabled(dynamic=True):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.1, remaining))

        return True

    async def is_readonly(self, dynamic: bool = False) -> bool:
        # if attr not exist, return None
        # if attr is like 'readonly', return empty string or True
        # if attr is like `readonly=false`, return the value
        readonly = False
        aria_readonly = False

        readonly_attr: bool | str | None = None
        aria_readonly_attr: bool | str | None = None
        mode: typing.Literal["auto", "dynamic"] = "dynamic" if dynamic else "auto"

        try:
            readonly_attr = await self.get_attr("readonly", mode=mode)
            aria_readonly_attr = await self.get_attr("aria-readonly", mode=mode)
        except Exception:
            LOG.exception(
                "Failed to get the readonly attribute",
                element=self.__static_element,
                element_id=self.get_id(),
            )

        if readonly_attr is not None:
            # readonly_attr should be bool or str
            if isinstance(readonly_attr, bool):
                readonly = readonly_attr
            if isinstance(readonly_attr, str):
                readonly = readonly_attr.lower() != "false"

        if aria_readonly_attr is not None:
            # aria_readonly_attr should be bool or str
            if isinstance(aria_readonly_attr, bool):
                aria_readonly = aria_readonly_attr
            if isinstance(aria_readonly_attr, str):
                aria_readonly = aria_readonly_attr.lower() != "false"

        return readonly or aria_readonly

    async def is_selectable(self) -> bool:
        return await self.get_selectable() or self.get_tag_name() in SELECTABLE_ELEMENT

    async def is_visible(self, must_visible_style: bool = True) -> bool:
        if not await bounded_lookup_call(self.get_locator().count):
            return False
        if not must_visible_style:
            return True
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        return await skyvern_frame.get_element_visible(self.get_locator())

    async def is_editable(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool:
        try:
            return await self.get_locator().is_editable(timeout=timeout)
        except Exception:
            LOG.info(
                "Failed to check element editable, considering it's not editable",
                exc_info=True,
                element_id=self.get_id(),
            )
            return False

    async def is_content_editable(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool:
        # A block inside a contenteditable host inherits editability without carrying the attribute, so
        # only the live DOM property can answer this.
        try:
            return await read_locator_is_content_editable(self.get_locator(), timeout=timeout) is True
        except Exception:
            LOG.info(
                "Failed to check element contenteditable, considering it's not contenteditable",
                exc_info=True,
                element_id=self.get_id(),
            )
            return False

    async def accepts_text_fill(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool | None:
        """Whether a fill/clear on this node can land text, or None when the live node was unreadable.
        Stronger than is_editable(): that follows a <label> to its control and answers for the control's
        readonly/disabled state, so a label for a radio, checkbox or file input reports editable even
        though every fill routed through it is rejected by type."""
        try:
            return await read_locator_accepts_text_fill(self.get_locator(), timeout=timeout)
        except Exception:
            LOG.info(
                "Failed to check whether the element accepts text input",
                exc_info=True,
                element_id=self.get_id(),
            )
            return None

    async def supports_text_input(self) -> bool:
        if self.get_tag_name().lower() in COMMON_INPUT_TAGS:
            return True
        if await self.is_editable():
            return True

        class_name = await self.get_attr("class")
        if class_name and "blinking-cursor" in class_name.lower():
            return True

        # Fallback for browser editable checks that fail closed on contenteditable elements.
        contenteditable = await self.get_attr("contenteditable")
        return contenteditable is not None and str(contenteditable).lower() != "false"

    async def is_child_of_pdf_object(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> bool:
        parent_locator = self.get_locator().locator("..")
        tag_name = await read_locator_tag_name(parent_locator, timeout=timeout)
        type_attr = await parent_locator.get_attribute("type", timeout=timeout)
        return tag_name is not None and tag_name.lower() == "object" and type_attr == "application/pdf"

    async def is_parent_of(self, target: ElementHandle) -> bool:
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        return await skyvern_frame.is_parent(await self.get_element_handler(), target)

    async def is_child_of(self, target: ElementHandle) -> bool:
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        return await skyvern_frame.is_parent(target, await self.get_element_handler())

    async def is_sibling_of(self, target: ElementHandle) -> bool:
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        return await skyvern_frame.is_sibling(await self.get_element_handler(), target)

    async def has_hidden_attr(self) -> bool:
        hidden: str | None = await self.get_attr("hidden", mode="dynamic")
        aria_hidden: str | None = await self.get_attr("aria-hidden", mode="dynamic")
        if hidden is not None and hidden.lower() != "false":
            return True
        if aria_hidden is not None and aria_hidden.lower() != "false":
            return True
        return False

    async def has_attr(self, attr_name: str, mode: typing.Literal["auto", "dynamic", "static"] = "auto") -> bool:
        value = await self.get_attr(attr_name, mode=mode)
        # FIXME(maybe?): already parsed the value of "disabled", "readonly" into boolean.
        # so the empty string values should be considered as FALSE value?
        # maybe need to come back to change it?
        if value:
            return True
        return False

    def get_element_dict(self) -> dict:
        return self.__static_element

    async def get_selectable(self) -> bool:
        if self.get_tag_name() == InteractiveElement.INPUT:
            input_type = await self.get_attr("type", mode="static")
            if input_type == "select-one" or input_type == "select-multiple":
                return True
        return self._selectable

    def get_tag_name(self) -> str:
        return self._tag_name

    def get_id(self) -> str:
        return self._id_cache

    def get_frame_id(self) -> str:
        return self._frame_id

    def get_attributes(self) -> dict:
        return self._attributes

    def requires_hover(self) -> bool:
        return bool(self._hover_only)

    async def hover_to_reveal(
        self,
        max_depth: int = 4,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        settle_delay_s: float = 0.15,
    ) -> bool:
        if not self.requires_hover():
            return False

        hover_target = self.get_locator()
        for depth in range(max_depth):
            try:
                await hover_target.scroll_into_view_if_needed()
                await hover_target.hover(timeout=timeout)
                await asyncio.sleep(settle_delay_s)
                if await self.get_locator().is_visible(timeout=timeout):
                    LOG.debug("Hover reveal succeeded", element_id=self.get_id(), depth=depth)
                    return True
            except Exception:
                LOG.debug(
                    "Hover attempt failed while trying to reveal element",
                    exc_info=True,
                    element_id=self.get_id(),
                    depth=depth,
                )

            parent_locator = hover_target.locator("..")
            try:
                if await bounded_lookup_call(parent_locator.count) != 1:
                    break
            except SkyvernPageAnalysisTimeout:
                raise
            except Exception:
                LOG.debug(
                    "Unable to evaluate parent locator during hover reveal", exc_info=True, element_id=self.get_id()
                )
                break
            hover_target = parent_locator

        LOG.debug("Hover reveal attempts exhausted", element_id=self.get_id())
        return False

    def get_options(self) -> list[SkyvernOptionType]:
        options = self.__static_element.get("options", None)
        if options is None:
            return []

        return typing.cast(typing.List[SkyvernOptionType], options)

    def get_frame(self) -> Page | Frame:
        return self.__frame

    def get_frame_index(self) -> int:
        return self.__static_element.get("frame_index", -1)

    def get_locator(self) -> Locator:
        return self.locator

    async def get_rect(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> FloatRect | None:
        if self._rect is not None:
            return self._rect
        self._rect = await self.get_locator().bounding_box(timeout=timeout)
        return self._rect

    async def get_element_handler(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> ElementHandle:
        handler = await self.locator.element_handle(timeout=timeout)
        assert handler is not None
        return handler

    async def should_use_navigation_instead_click(self, page: Page) -> str | None:
        if await self.get_attr("target", mode="static") != "_blank" and not await self.is_child_of_pdf_object():
            return None

        href: str | None = await self.get_attr("href", mode="static")
        if not href:
            return None

        href_url = urlparse(href)
        if href_url.scheme.lower() not in ["http", "https"]:
            return None

        if not href_url.netloc:
            return None

        cur_url = urlparse(page.url)
        if href_url.netloc.lower() == cur_url.netloc.lower():
            return None

        return href

    async def resolve_http_href(self, page: Page) -> str | None:
        """Return the anchor's ``href`` as an absolute ``http``/``https`` URL.

        Returns ``None`` for non-anchor elements, empty/fragment-only hrefs, and
        any scheme other than http/https (``javascript:``, ``mailto:``, ``tel:``…).
        Browser-normalized hrefs are preferred so ``<base>`` and iframe URL
        resolution match click behavior; ``urljoin`` (which correctly treats
        root paths like ``/billpay`` as absolute against the origin) remains a
        fallback for evaluate failures.
        """
        if self.get_tag_name() != InteractiveElement.A:
            return None

        raw_href: str | None = await self.get_attr("href", mode="static")
        if not raw_href:
            return None

        href = raw_href.strip()
        if not href or href.startswith("#"):
            return None

        resolved: str | None = None
        try:
            normalized = await read_resolved_anchor_href(self.get_frame(), await self.get_element_handler())
        except Exception:
            normalized = None
        if isinstance(normalized, str) and normalized.strip():
            resolved = normalized.strip()

        if not resolved:
            # Base the fallback on the owning frame's URL so root-relative
            # hrefs inside a cross-origin iframe resolve against the frame's
            # origin, not the top-level page's origin.
            frame_url: str | None = None
            try:
                frame_url = self.get_frame().url
            except Exception:
                frame_url = None
            resolved = urljoin(frame_url or page.url, href)

        parsed = urlparse(resolved)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if not parsed.netloc:
            return None

        return resolved

    async def try_navigate_via_href(
        self, page: Page, *, on_response: typing.Callable[[Response], None] | None = None
    ) -> str | None:
        """Follow this anchor's ``href`` directly via its owning frame.

        Intended for the ``blocking_element is None and blocked=True`` branch of
        ``chain_click``: an untracked overlay is intercepting the anchor and a
        coordinate click would dispatch overlay JS, which can navigate to an
        unintended URL.  Following the href avoids that side effect entirely.

        Returns the resolved URL on success or ``None`` when no HTTP(S) URL can be derived
        or frame navigation fails. Raises ``SkyvernHTTPException`` for a blocked URL.
        """
        # TODO: share a lower-level href-resolution + goto/download-success
        # helper with ``navigate_to_a_href``.  Keep the entry points separate:
        # that one is pre-click tab/download guarding, this one is a post-
        # click-failure fallback when coordinate click would be unsafe.
        resolved = await self.resolve_http_href(page)
        if not resolved:
            return None

        target = await self.get_attr("target", mode="static")
        if target and target.strip().lower() != "_self":
            return None

        resolved = await asyncio.to_thread(validate_fetch_url, resolved)

        try:
            frame = self.get_frame()
        except Exception:
            LOG.warning(
                "Unable to resolve anchor owning frame; falling back to coordinate click",
                exc_info=True,
                href=resolved,
                current_url=page.url,
            )
            return None

        LOG.info(
            "Navigating to anchor href to bypass unsafe coordinate fallback",
            href=resolved,
            current_url=page.url,
            element_id=self.get_id(),
        )
        try:
            response = await explain_refused_redirect(
                frame.goto(resolved, timeout=settings.BROWSER_LOADING_TIMEOUT_MS), validate_fetch_url, frame
            )
        except BlockedHost:
            raise
        except Exception as e:
            error = str(e)
            # Same exceptions ``navigate_to_a_href`` treats as effective
            # navigations: aborted downloads and download-in-progress.
            if "net::ERR_ABORTED" in error:
                return resolved
            if "Download is starting" in error:
                return resolved
            LOG.warning(
                "Failed to navigate to anchor href; falling back to coordinate click",
                exc_info=True,
                href=resolved,
                current_url=page.url,
            )
            return None

        # Outside the except above on purpose: that handler swallows every failure into a
        # coordinate-click fallback, which would turn a blocked redirect hop into a click.
        await revalidate_redirect_chain(response, validate_fetch_url, page.goto)
        if on_response is not None and response is not None:
            on_response(response)
        return resolved

    async def find_blocking_element(
        self, dom: DomUtil, incremental_page: IncrementalScrapePage | None = None
    ) -> tuple[SkyvernElement | None, bool]:
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        blocking_element_id, blocked = await skyvern_frame.get_blocking_element_id(await self.get_element_handler())
        if not blocking_element_id:
            return None, blocked

        if await dom.check_id_in_dom(blocking_element_id):
            return await dom.get_skyvern_element_by_id(blocking_element_id), blocked

        if incremental_page and incremental_page.check_id_in_page(blocking_element_id):
            return await SkyvernElement.create_from_incremental(incremental_page, blocking_element_id), blocked

        return None, blocked

    async def find_element_in_label_children(
        self, dom: DomUtil, element_type: InteractiveElement
    ) -> SkyvernElement | None:
        element_id = self.find_element_id_in_label_children(element_type=element_type)
        if not element_id:
            return None
        return await dom.get_skyvern_element_by_id(element_id=element_id)

    def find_element_id_in_label_children(self, element_type: InteractiveElement) -> str | None:
        tag_name = self.get_tag_name()
        if tag_name != "label":
            raise ElementIsNotLabel(tag_name)

        children: list[dict] = self.__static_element.get("children", [])
        for child in children:
            if not child.get("interactable"):
                continue

            if child.get("tagName") == element_type:
                return child.get("id")

        return None

    def find_deepest_interactable_descendant_in_single_chain(self, *, include_disabled: bool = False) -> str | None:
        children = self.__static_element.get("children")
        if not isinstance(children, list):
            return None
        entries: list[tuple[tuple[int, ...], str]] = []

        # Descendants are raw static dicts, not SkyvernElement instances; use the shared attr parser.
        def _walk(nodes: list[dict], path: tuple[int, ...]) -> None:
            for idx, item in enumerate(nodes):
                if not isinstance(item, dict):
                    continue
                child_path = (*path, idx)
                node_id = item.get("id")
                if not (isinstance(node_id, str) and node_id):
                    grandchildren = item.get("children")
                    if isinstance(grandchildren, list):
                        _walk(grandchildren, child_path)
                    continue
                if not (item.get("interactable", False) and not item.get("hoverOnly", False)):
                    grandchildren = item.get("children")
                    if isinstance(grandchildren, list):
                        _walk(grandchildren, child_path)
                    continue
                attrs = item.get("attributes")
                # Static children expose attrs only; CSS style-disabled is caught by the later dynamic check.
                # include_disabled keeps a statically-disabled candidate for callers that wait_until_enabled it.
                if not include_disabled and isinstance(attrs, dict) and self._disabled_attrs_indicate_disabled(attrs):
                    grandchildren = item.get("children")
                    if isinstance(grandchildren, list):
                        _walk(grandchildren, child_path)
                    continue
                entries.append((child_path, node_id))
                grandchildren = item.get("children")
                if isinstance(grandchildren, list):
                    _walk(grandchildren, child_path)

        _walk(children, ())
        if not entries:
            return None

        # When viable candidates appear in separate ancestor-descendant
        # branches there is no unambiguous target — retargeting would
        # guess.  Keep the original disabled-element failure instead.
        for i in range(len(entries)):
            pi = entries[i][0]
            for j in range(i + 1, len(entries)):
                pj = entries[j][0]
                if not (pi[: len(pj)] == pj or pj[: len(pi)] == pi):
                    LOG.warning(
                        "Multiple viable single-chain descendants in separate branches; no retarget",
                        parent_id=self.get_id(),
                        candidate_ids=[e[1] for e in entries],
                    )
                    return None

        entries.sort(key=lambda x: len(x[0]), reverse=True)
        return entries[0][1]

    async def find_label_for(
        self, dom: DomUtil, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS
    ) -> SkyvernElement | None:
        if self.get_tag_name() != "label":
            return None

        for_id = await self.get_attr("for")
        if for_id == "":
            return None

        locator = self.get_frame().locator(f"[id='{for_id}']")
        # supposed to be only one element, since id is unique in the whole DOM
        if await bounded_lookup_call(locator.count) != 1:
            return None

        unique_id = await locator.get_attribute(SKYVERN_ID_ATTR, timeout=timeout)
        if unique_id is None:
            return None

        try:
            return await dom.get_skyvern_element_by_id(unique_id)
        except MissingElementDict:
            # The for= control is live but was not scraped; an unmapped control is None, not a failed click.
            return None

    @staticmethod
    async def _label_click_forwards_to_descendant(label_locator: Locator, *, fail_closed: bool = False) -> bool:
        # HTML forwards a <label> click to its control only when the pointer does not
        # land on interactive content nested inside; an <a href>/<button> descendant
        # handles the click itself (navigating) instead of toggling the control.
        # On a probe failure (detached frame, destroyed context) the caller chooses the
        # fallback: fail_closed=True treats the label as forwarding so it is refused
        # rather than clicked unvetted.
        try:
            return await bounded_lookup_call(label_locator.locator("a[href], button").count) > 0
        except SkyvernPageAnalysisTimeout:
            raise
        except Exception:
            return fail_closed

    async def is_safe_for_checkbox_direct_click(self) -> bool:
        # A checkbox blocker is safe to click directly only when the click cannot be
        # intercepted by actionable content that would navigate/submit: the blocker
        # must not itself be an <a href>/<button>, nor a <label> wrapping one. Any
        # probe failure or anomalous result fails closed (treated as unsafe).
        locator = self.get_locator()
        try:
            is_interactive = await read_whether_link_or_button(self.get_frame(), await self.get_element_handler())
        except Exception:
            return False
        if not isinstance(is_interactive, bool) or is_interactive:
            return False
        if self.get_tag_name() != "label":
            return True
        try:
            return await bounded_lookup_call(locator.locator("a[href], button").count) == 0
        except SkyvernPageAnalysisTimeout:
            raise
        except Exception:
            return False

    async def find_bound_label_by_attr_id(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> Locator | None:
        if self.get_tag_name() == "label":
            return None

        element_id: str = await self.get_attr("id", timeout=timeout)
        if not element_id:
            return None

        locator = self.get_frame().locator(f"label[for='{element_id}']")
        cnt = await bounded_lookup_call(locator.count)
        if cnt == 1:
            if await self._label_click_forwards_to_descendant(locator):
                return None
            return locator

        return None

    async def find_bound_label_by_direct_parent(
        self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS
    ) -> Locator | None:
        if self.get_tag_name() == "label":
            return None

        parent_locator = self.get_locator().locator("..")
        cnt = await bounded_lookup_call(parent_locator.count)
        if cnt != 1:
            return None

        timeout_sec = timeout / 1000
        async with asyncio.timeout(timeout_sec):
            tag_name = await read_locator_tag_name(parent_locator)
            if not tag_name:
                return None

            if tag_name.lower() != "label":
                return None

            if await self._label_click_forwards_to_descendant(parent_locator):
                return None

            return parent_locator

    async def find_selectable_child(self, dom: DomUtil) -> SkyvernElement | None:
        # BFS to find the first selectable child
        index = 0
        queue = [self]
        while index < len(queue):
            item = queue[index]
            if item.is_interactable() and await item.is_selectable():
                return item

            try:
                for_element = await item.find_label_for(dom=dom)
                if for_element is not None and await for_element.is_selectable():
                    return for_element
            except Exception:
                LOG.error(
                    "Failed to find element by label-for",
                    element=item.__static_element,
                    exc_info=True,
                )

            children: list[dict] = item.__static_element.get("children", [])
            for child in children:
                child_id = child.get("id", "")
                child_element = await dom.get_skyvern_element_by_id(child_id)
                queue.append(child_element)

            index += 1
        return None

    async def find_interactable_anchor_child(
        self, dom: DomUtil, element_type: InteractiveElement
    ) -> SkyvernElement | None:
        index = 0
        queue = [self]
        while index < len(queue):
            item = queue[index]
            if item.is_interactable() and item.get_tag_name() == element_type:
                return item

            try:
                for_element = await item.find_label_for(dom=dom)
                if for_element is not None and for_element.get_tag_name() == element_type:
                    return for_element
            except Exception:
                LOG.error(
                    "Failed to find element by label-for",
                    element=item.__static_element,
                    exc_info=True,
                )

            children: list[dict] = item.__static_element.get("children", [])
            for child in children:
                child_id = child.get("id", "")
                child_element = await dom.get_skyvern_element_by_id(child_id)
                queue.append(child_element)

            index += 1
        return None

    async def find_file_input_in_children(self) -> Locator | None:
        """Sometime the file input is invisible on the page, so it won't exist in the element tree, but it can be found in the DOM."""
        locator = self.get_locator().locator('input[type="file"]')
        if await bounded_lookup_call(locator.count) != 1:
            return None
        return locator

    async def get_attr(
        self,
        attr_name: str,
        mode: typing.Literal["auto", "dynamic", "static"] = "auto",
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
    ) -> typing.Any:
        """
        mode:
            auto: use value from the self.get_attributes() first. if empty, then try to get the value from the locator.get_attribute()
            dynamic: always use locator.get_attribute()
            static: always use self.get_attributes()
        """
        if mode != "dynamic":
            attr = self.get_attributes().get(attr_name)
            if attr is not None or mode == "static":
                return attr

        return await self.locator.get_attribute(attr_name, timeout=timeout)

    async def focus(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        await self.get_locator().focus(timeout=timeout)

    async def refresh_locator_if_stale(self) -> None:
        """Re-resolve via the tag-name xpath (same fallback as get_skyvern_element_by_id)
        when the scraped css selector is missing or ambiguous after a page mutation.
        Best-effort for missing targets; ambiguous targets must resolve uniquely or fail."""
        match_count = await self._safe_match_count(self.get_locator())
        if match_count == 1:
            return
        xpath: str | None = self.get_element_dict().get("xpath")
        if xpath:
            fresh_locator = self.get_frame().locator(f"xpath={xpath}")
            if await self._safe_match_count(fresh_locator) == 1:
                LOG.info(
                    "Re-resolved stale or ambiguous element locator by xpath",
                    element_id=self.get_id(),
                    xpath=xpath,
                    previous_match_count=match_count,
                )
                self.locator = fresh_locator
                return

        if match_count > 1:
            raise MultipleElementsFound(
                num=match_count,
                selector=str(self.get_locator()),
                element_id=self.get_id(),
            )

    async def _safe_match_count(self, locator: Locator) -> int:
        # count() itself raises when the locator's frame detached; that means 0 matches
        # here, not a new error to surface.
        try:
            return await bounded_lookup_call(locator.count)
        except Exception as exc:
            if is_engine_error(exc, self._engine_selection) and is_element_detached_error(exc):
                return 0
            raise

    async def _classify_typing_timeout(self, exc: BaseException) -> None:
        """Raise MissingElement when the typing target vanished mid-action; otherwise
        return so the caller re-raises the original timeout (a readiness problem)."""
        if await self._safe_match_count(self.get_locator()) == 0:
            raise MissingElement(element_id=self.get_id()) from exc

    async def input_sequentially(
        self,
        text: str,
        default_timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        *,
        clear_for_key_retry: bool = False,
    ) -> None:
        retry_strategy = None
        if clear_for_key_retry:
            strategy = EventStrategyFactory.get_input_strategy()
            if strategy.supports_full_secret_retry():
                retry_strategy = strategy
        await self.refresh_locator_if_stale()
        target: ElementHandle | None = None
        try:
            if clear_for_key_retry:
                if retry_strategy is not None:
                    target = await self.get_element_handler(timeout=default_timeout)
                await self.input_clear()
                await self.refresh_locator_if_stale()
            locator = self.get_locator()
            if target is not None:
                await cover_typed_redacted_values(None, locator, text)
                if (
                    await target.evaluate("(element) => element.isConnected")
                    and await locator.evaluate(
                        "(element, target) => element === target && element.type === 'text' && element.value === ''",
                        target,
                        timeout=default_timeout,
                    )
                    and EventStrategyFactory.get_input_strategy() is retry_strategy
                ):
                    record_typed_login(self.get_frame(), text)
                    await EventStrategyFactory.type_text(locator.page, locator, text)
                    return
            await handler_utils.input_sequentially(locator, text, timeout=default_timeout, realm=self.get_frame())
        except Exception as exc:
            if is_engine_error(exc, self._engine_selection) and is_incompatible_text_input_error(exc):
                raise InvalidElementForTextInput(element_id=self.get_id(), tag_name=self.get_tag_name())
            if not is_engine_timeout_error(exc, self._engine_selection):
                raise
            await self._classify_typing_timeout(exc)
            raise
        finally:
            if target is not None:
                with suppress(Exception):
                    await target.dispose()

    async def mark_totp_box(self, page: Page, expected_digits: int) -> None:
        """Keep the smallest filled group length and this box's privacy provenance."""
        record_minimum = (
            "const previous = Number(root.getAttribute('data-skyvern-otp-filled'));"
            f"root.setAttribute('data-skyvern-otp-filled', String(Number.isInteger(previous) && previous >= 2 ? Math.min(previous, {expected_digits}) : {expected_digits}));"
        )
        await SkyvernFrame.evaluate(
            frame=self.get_frame(),
            expression="""(element) => {
                const root = element.ownerDocument.documentElement;
            """
            + record_minimum
            + """
                element.setAttribute("data-skyvern-otp-box", "1");
            }""",
            arg=await self.get_element_handler(),
        )
        if self.get_frame() is not page:
            await SkyvernFrame.evaluate(
                frame=page,
                expression="() => {const root = document.documentElement;" + record_minimum + "}",
            )

    async def apply_secret_visual_mask(self) -> None:
        try:
            tag_name = self.get_tag_name().lower()
            if tag_name == InteractiveElement.INPUT and str(await self.get_attr("type")).lower() == "password":
                return

            await SkyvernFrame.evaluate(
                frame=self.get_frame(),
                expression=SECRET_VISUAL_MASK_SCRIPT,
                arg=await self.get_element_handler(),
            )
        except Exception:
            LOG.warning("Failed to apply secret visual mask", exc_info=True, element_id=self.get_id())

    async def press_key(self, key: str, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        await self.get_locator().press(key=key, timeout=timeout)

    async def press_fill(self, text: str, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        await self.refresh_locator_if_stale()
        locator = self.get_locator()
        await before_typing(self.get_frame(), locator, text)
        try:
            await EventStrategyFactory.type_text(locator.page, locator, text)
        except Exception as exc:
            if not is_engine_timeout_error(exc, self._engine_selection):
                raise
            await self._classify_typing_timeout(exc)
            raise

    async def input(self, text: str, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        if self.get_tag_name().lower() not in COMMON_INPUT_TAGS:
            await self.input_fill(text, timeout=timeout)
            return
        await self.input_sequentially(text=text, default_timeout=timeout)

    async def input_fill(self, text: str, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        locator = self.get_locator()
        await before_typing(self.get_frame(), locator, text)
        try:
            await locator.fill(text, timeout=timeout)
        except Exception as exc:
            if not is_engine_error(exc, self._engine_selection):
                raise
            if is_incompatible_text_input_error(exc):
                raise InvalidElementForTextInput(element_id=self.get_id(), tag_name=self.get_tag_name())
            raise

    async def commit_input_value(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        # An atomic fill emits only `input`, so a form that tracks edits on `change`/`blur` keeps its own state
        # empty and leaves its submit disabled while the field visibly holds the value. Best effort: a dispatch
        # failure must not fail a write that already landed.
        locator = self.get_locator()
        for event_name in ("change", "blur"):
            try:
                await locator.dispatch_event(event_name, timeout=timeout)
            except Exception:
                LOG.debug(
                    "Failed to dispatch commit event after an atomic fill",
                    event_name=event_name,
                    element_id=self.get_id(),
                )

    async def input_clear(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        locator = self.get_locator()
        try:
            await EventStrategyFactory.clear_field(locator.page, locator, char_count=0)
        except Exception as exc:
            if not is_engine_error(exc, self._engine_selection):
                raise
            if is_incompatible_text_input_error(exc):
                raise InvalidElementForTextInput(element_id=self.get_id(), tag_name=self.get_tag_name())
            raise

    async def check(
        self,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        organization_id: str | None = None,
    ) -> None:
        # HACK: sometimes playwright will raise exception when checking the element.
        # we need to trigger the hack to check again in several seconds
        try:
            await self.get_locator().check(timeout=timeout)
        except Exception:
            LOG.info(
                "Failed to check the element at the first time, trigger the hack to check again",
                exc_info=True,
                element_id=self.get_id(),
            )
            wait_config = await get_or_create_wait_config(task_id, workflow_run_id, organization_id)
            await asyncio.sleep(get_wait_time(wait_config, "checkbox_retry_delay", default=2.0))
            if await bounded_lookup_call(self.get_locator().count) == 0:
                LOG.info("Element is not on the page, the checking should work", element_id=self.get_id())
                return
            await self.get_locator().check(timeout=timeout)

    async def uncheck(
        self,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        organization_id: str | None = None,
    ) -> None:
        # HACK: sometimes playwright will raise exception when unchecking the element.
        # we need to trigger the hack to uncheck again in several seconds
        try:
            await self.get_locator().uncheck(timeout=timeout)
        except Exception:
            LOG.info(
                "Failed to uncheck the element at the first time, trigger the hack to uncheck again",
                exc_info=True,
                element_id=self.get_id(),
            )
            wait_config = await get_or_create_wait_config(task_id, workflow_run_id, organization_id)
            await asyncio.sleep(get_wait_time(wait_config, "checkbox_retry_delay", default=2.0))
            if await bounded_lookup_call(self.get_locator().count) == 0:
                LOG.info("Element is not on the page, the unchecking should work", element_id=self.get_id())
                return
            await self.get_locator().uncheck(timeout=timeout)

    async def move_mouse_to_safe(
        self,
        page: Page,
        task_id: str | None = None,
        step_id: str | None = None,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
    ) -> tuple[float, float] | tuple[None, None]:
        element_id = self.get_id()
        try:
            return await self.move_mouse_to(page, timeout=timeout)
        except NoElementBoudingBox:
            LOG.info(
                "Failed to move mouse to the element - NoElementBoudingBox",
                sampling=True,
                task_id=task_id,
                step_id=step_id,
                element_id=element_id,
                exc_info=True,
            )
        except ElementOutOfCurrentViewport:
            LOG.info(
                "Failed to move mouse to the element - ElementOutOfCurrentViewport",
                sampling=True,
                task_id=task_id,
                step_id=step_id,
                element_id=element_id,
                exc_info=True,
            )
        except Exception:
            LOG.warning(
                "Failed to move mouse to the element - unexpectd exception",
                task_id=task_id,
                step_id=step_id,
                element_id=element_id,
                exc_info=True,
            )
        return None, None

    async def move_mouse_to(
        self, page: Page, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS
    ) -> tuple[float, float]:
        # Resolve the element into the live viewport before reading its box, then
        # re-read the box. Reading it first can yield a document-level off-screen
        # coordinate (e.g. y far below the fold) that would become the humanized
        # cursor target and drive a cross-document cursor traversal (SKY-15195).
        # scroll_into_view is the element's established scroll/actionability contract.
        await self.scroll_into_view(timeout=timeout)

        bounding_box = await self.get_locator().bounding_box(timeout=timeout)
        if not bounding_box:
            raise NoElementBoudingBox(element_id=self.get_id())
        x, y, width, height = bounding_box["x"], bounding_box["y"], bounding_box["width"], bounding_box["height"]

        # calculate the click point, use open interval to avoid clicking on the border
        epsilon = 0.01
        dest_x = uniform(x + epsilon, x + width - epsilon) if width > 2 * epsilon else (x + width) / 2
        dest_y = uniform(y + epsilon, y + height - epsilon) if height > 2 * epsilon else (y + height) / 2

        if dest_x < 0 or dest_y < 0:
            raise ElementOutOfCurrentViewport(element_id=self.get_id())

        await EventStrategyFactory.move_cursor(page, dest_x, dest_y)

        return dest_x, dest_y

    async def click(
        self,
        page: Page,
        dom: DomUtil | None = None,
        incremental_page: IncrementalScrapePage | None = None,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        engine_selection: BrowserEngineSelection | None = None,
        intercept_js_fallback_label: str | None = None,
    ) -> None:
        if not await self.wait_until_enabled(timeout=timeout):
            raise InteractWithDisabledElement(element_id=self.get_id())

        pointer_intercepted = False
        try:
            # Route through the active cursor strategy so alternate profiles can
            # dispatch their own click sequence (explicit mouse.down/up).
            # The strategy is responsible for moving to the element first; the
            # DEFAULT path still ends up calling locator.click(timeout=timeout)
            # so Playwright actionability is preserved.
            await EventStrategyFactory.click_element(page, self.get_locator(), timeout=timeout)
            return
        except Exception as exc:
            LOG.info("Failed to click by playwright", exc_info=True, element_id=self.get_id())
            if is_post_dispatch_click_timeout(exc, engine_selection):
                LOG.info(
                    "Click side effect detected via navigation-wait timeout — skipping fallback chain",
                    element_id=self.get_id(),
                )
                return
            pointer_intercepted = is_pointer_interception_error(exc)

        if dom is not None:
            # try to click on the blocking element
            try:
                await self.scroll_into_view(timeout=timeout)
                blocking_element, _ = await self.find_blocking_element(dom=dom, incremental_page=incremental_page)
                if blocking_element:
                    LOG.debug("Find the blocking element", element_id=blocking_element.get_id())
                    await blocking_element.get_locator().click(timeout=timeout)
                    return
            except Exception as exc:
                if is_post_dispatch_click_timeout(exc, engine_selection):
                    LOG.info(
                        "Blocking-element click side effect detected via navigation-wait timeout — skipping fallback chain",
                        element_id=self.get_id(),
                    )
                    return
                LOG.info("Failed to click on the blocking element", exc_info=True, element_id=self.get_id())

        if intercept_js_fallback_label is not None and pointer_intercepted:
            interceptor_matches_label = False
            try:
                await self.scroll_into_view(timeout=timeout)
                interceptor_matches_label = await self._pointer_interceptor_matches_label(intercept_js_fallback_label)
            except Exception:
                interceptor_matches_label = False
            if interceptor_matches_label:
                try:
                    await self.click_in_javascript()
                    return
                except Exception:
                    LOG.info("Failed intercept JS-click fallback", exc_info=True, element_id=self.get_id())
            else:
                LOG.info(
                    "Intercept JS-click fallback skipped: hit target lacks the expected local option label",
                    element_id=self.get_id(),
                )

        try:
            await self.scroll_into_view(timeout=timeout)
            await self.coordinate_click(page=page, timeout=timeout)
            return
        except Exception:
            LOG.info("Failed to click by coordinate", exc_info=True, element_id=self.get_id())

        await self.scroll_into_view(timeout=timeout)
        await self.click_in_javascript()
        return

    async def click_in_javascript(self) -> None:
        skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
        await skyvern_frame.click_element_in_javascript(await self.get_element_handler())

    async def _pointer_interceptor_matches_label(self, expected_label: str) -> bool:
        normalized_expected = " ".join(expected_label.split()).casefold()
        if not normalized_expected:
            return False
        try:
            result = await SkyvernFrame.evaluate(
                frame=self.get_frame(),
                expression=_POINTER_INTERCEPTOR_LOCAL_TEXT_JS,
                arg=await self.get_element_handler(),
            )
        except Exception:
            return False
        if not isinstance(result, list):
            return False
        return any(
            isinstance(candidate, str) and " ".join(candidate.split()).casefold() == normalized_expected
            for candidate in result
        )

    async def coordinate_click(
        self,
        page: Page,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
        click_count: int = 1,
        *,
        click_at: typing.Callable[[float, float], typing.Awaitable[None]] | None = None,
    ) -> None:
        click_x, click_y = await self.move_mouse_to(page=page, timeout=timeout)
        if click_count == 2:
            await page.mouse.dblclick(click_x, click_y)
        elif click_count >= 3:
            await page.mouse.click(click_x, click_y, click_count=click_count)
        else:
            await (click_at or page.mouse.click)(click_x, click_y)

    async def blur(self) -> None:
        if not await self.is_visible():
            return
        await SkyvernFrame.evaluate(
            frame=self.get_frame(), expression="(element) => element.blur()", arg=await self.get_element_handler()
        )

    async def scroll_into_view(self, timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS) -> None:
        if not await self.is_visible():
            return

        # Step 1: Use native element.scrollIntoView() which handles both window scrolling
        # AND nested scrollable containers (e.g., SPA app shells with overflow-y: auto).
        # See SKY-8748 for the motivating case. Falls back to window-level scroll if the
        # native call fails (e.g., detached elements).
        try:
            skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
            element_handler = await self.get_element_handler(timeout=timeout)
            await skyvern_frame.scroll_into_view(element_handler)
        except Exception:
            LOG.info(
                "Failed to scrollIntoView via native JS, falling back to window scroll",
                exc_info=True,
                element_id=self.get_id(),
            )
            try:
                target_x: int | None = None
                target_y: int | None = None

                rect = await self.get_rect(timeout=timeout)
                element_x: int | None = None
                element_y: int | None = None
                if rect is not None:
                    element_x = rect["x"] if rect["x"] > 0 else None
                    element_y = rect["y"] if rect["y"] > 0 else None

                # Center the element on the live viewport, not the settings default: the viewport
                # can be smaller (a dynamic override), and centering on 1920x1080 would scroll the
                # element off the actual surface. get_frame() is a Page | Frame — a Frame exposes its
                # owning Page via .page while a Page owns viewport_size directly, so resolve to
                # whichever carries the viewport. Only a concrete dict with positive integer
                # width/height is used; otherwise fall back to settings.
                frame_or_page = self.get_frame()
                viewport_owner = frame_or_page.page if hasattr(frame_or_page, "page") else frame_or_page
                frame_viewport = getattr(viewport_owner, "viewport_size", None)
                viewport_width = settings.BROWSER_WIDTH
                viewport_height = settings.BROWSER_HEIGHT
                if isinstance(frame_viewport, dict):
                    fv_width = frame_viewport.get("width")
                    fv_height = frame_viewport.get("height")
                    if isinstance(fv_width, int) and isinstance(fv_height, int) and fv_width > 0 and fv_height > 0:
                        viewport_width = fv_width
                        viewport_height = fv_height

                if element_y is not None:
                    target_y = max(int(element_y - (viewport_height / 2)), 0)

                if element_x is not None:
                    target_x = max(int(element_x - (viewport_width / 2)), 0)

                skyvern_frame = await SkyvernFrame.create_instance(self.get_frame())
                if target_x is not None and target_y is not None:
                    await skyvern_frame.safe_scroll_to_x_y(target_x, target_y)
            except Exception:
                LOG.info(
                    "Fallback window scroll also failed, ignoring",
                    exc_info=True,
                    element_id=self.get_id(),
                )

        # Step 2: Playwright actionability confirmation. After Step 1, the element should
        # already be in the viewport so this check passes quickly.
        # Confirm via the Locator, not a resolved ElementHandle: a Locator re-resolves the
        # selector on every internal actionability retry, so a mid-wait DOM re-render can't
        # leave it holding a stale, detached handle.
        try:
            await self.get_locator().scroll_into_view_if_needed(timeout=timeout)
        except Exception as exc:
            if not is_engine_timeout_error(exc, self._engine_selection) and not is_element_detached_error(exc):
                raise
            LOG.warning(
                "Scroll into view timed out or element detached mid-scroll",
                element_id=self.get_id(),
            )
            await self.blur()
            await self.focus(timeout=timeout)

        # Wait for scrolling to complete
        await scroll_into_view_wait()

    async def calculate_min_y_distance_to(
        self,
        target_locator: Locator,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
    ) -> float:
        self_rect = await self.get_locator().bounding_box(timeout=timeout)
        target_rect = await target_locator.bounding_box(timeout=timeout)
        if self_rect is None or target_rect is None:
            return float("inf")  # Return infinity as the distance when element rect is not available

        y_1 = self_rect["y"] + self_rect["height"] - target_rect["y"]
        y_2 = self_rect["y"] - (target_rect["y"] + target_rect["height"])

        # if y1 * y2 <= 0, it means the two elements are overlapping
        if y_1 * y_2 <= 0:
            return 0

        return min(
            abs(y_1),
            abs(y_2),
        )

    async def calculate_min_x_distance_to(
        self,
        target_locator: Locator,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
    ) -> float:
        self_rect = await self.get_locator().bounding_box(timeout=timeout)
        target_rect = await target_locator.bounding_box(timeout=timeout)
        if self_rect is None or target_rect is None:
            return float("inf")  # Return infinity as the distance when element rect is not available

        x_1 = self_rect["x"] + self_rect["width"] - target_rect["x"]
        x_2 = self_rect["x"] - (target_rect["x"] + target_rect["width"])

        # if x1 * x2 <= 0, it means the two elements are overlapping
        if x_1 * x_2 <= 0:
            return 0

        return min(
            abs(x_1),
            abs(x_2),
        )

    async def is_next_to_element(
        self,
        target_locator: Locator,
        max_x_distance: float = 0,
        max_y_distance: float = 0,
        timeout: float = settings.BROWSER_ACTION_TIMEOUT_MS,
    ) -> bool:
        if max_x_distance > 0 and await self.calculate_min_x_distance_to(target_locator, timeout) > max_x_distance:
            return False

        if max_y_distance > 0 and await self.calculate_min_y_distance_to(target_locator, timeout) > max_y_distance:
            return False

        return True

    async def navigate_to_a_href(
        self, page: Page, *, on_response: typing.Callable[[Response], None] | None = None
    ) -> str | None:
        if self.get_tag_name() != InteractiveElement.A:
            return None

        href = await self.should_use_navigation_instead_click(page)
        if not href:
            return None

        href = await asyncio.to_thread(validate_fetch_url, href)

        origin_url = page.url
        LOG.info(
            "Trying to navigate to the <a> href link instead of clicking",
            href=href,
            current_url=origin_url,
        )
        try:
            response = await explain_refused_redirect(
                page.goto(href, timeout=settings.BROWSER_LOADING_TIMEOUT_MS), validate_fetch_url, page
            )
        except BlockedHost:
            raise
        except Exception as e:
            # some cases use this method to download a file. but it will be redirected away soon
            # and agent will run into ABORTED error.
            error = str(e)
            if "net::ERR_ABORTED" in error:
                return href

            # some cases playwright will raise error like "Page.goto: Download is starting"
            if "Page.goto: Download is starting" in error:
                return href

            LOG.warning("Failed to navigate to the <a> href link", exc_info=True, href=href, current_url=page.url)
            raise FailToOpenLink(page_moved=page.url != origin_url) from e

        await revalidate_redirect_chain(response, validate_fetch_url, page.goto)
        if on_response is not None and response is not None:
            on_response(response)
        return href

    async def refresh_select_options(self) -> tuple[list, str] | None:
        if self.get_tag_name() != InteractiveElement.SELECT:
            return None

        frame = await SkyvernFrame.create_instance(self.get_frame())
        options, selected_value = await frame.get_select_options(await self.get_element_handler())
        self.__static_element["options"] = options
        if "attributes" in self.__static_element:
            self.__static_element["attributes"]["selected"] = selected_value
            self._attributes = self.__static_element["attributes"]
        return options, selected_value


class DomUtil:
    """
    DomUtil is a python interface to interact with the DOM.
    The ultimate goal here is to provide a full python-js interaction.
    Some functions like wait_for_xxx should be supposed to define here.
    """

    def __init__(
        self,
        scraped_page: ScrapedPage,
        page: Page,
        engine_selection: BrowserEngineSelection | None = None,
    ) -> None:
        self.scraped_page = scraped_page
        self.page = page
        # Inherit the run's pinned engine from the scraped page's browser state when a caller does not
        # pass one explicitly, so element error catches classify against THIS run's engine without every
        # construction site threading it. A non-ScrapedPage (e.g. a test double) leaves it None → stock.
        if engine_selection is None and isinstance(scraped_page, ScrapedPage):
            engine_selection = scraped_page._browser_state.engine_selection
        self.engine_selection = engine_selection

    async def check_id_in_dom(self, element_id: str) -> bool:
        css_selector = self.scraped_page.id_to_css_dict.get(element_id, "")
        if css_selector:
            return True
        return False

    async def get_skyvern_element_by_id(self, element_id: str, *, allow_xpath_fallback: bool = True) -> SkyvernElement:
        element = self.scraped_page.id_to_element_dict.get(element_id)
        if not element:
            raise MissingElementDict(element_id)

        frame = self.scraped_page.id_to_frame_dict.get(element_id)
        if not frame:
            raise MissingElementInIframe(element_id)

        css = self.scraped_page.id_to_css_dict.get(element_id)
        if not css:
            raise MissingElementInCSSMap(element_id)

        locator, frame_content = await resolve_locator(
            self.scraped_page, self.page, frame, css, engine_selection=self.engine_selection
        )

        num_elements = await bounded_lookup_call(locator.count)
        if num_elements < 1:
            if not allow_xpath_fallback:
                raise MissingElement(selector=css, element_id=element_id)
            xpath: str | None = element.get("xpath")
            if not xpath:
                LOG.warning("No elements found with css. Validation failed.", css=css, element_id=element_id)
                raise MissingElement(selector=css, element_id=element_id)
            else:
                # WARNING: current xpath is based on the tag name.
                # It can only represent the element position in the DOM tree with tag name, it's not 100% reliable.
                # As long as the current position has the same element with the tag name, the locator can be found.
                # (maybe) we should validate the element hash to make sure the element is the same?
                LOG.info("Fallback to locator element by xpath.", xpath=xpath, element_id=element_id, sampling=True)
                locator = frame_content.locator(f"xpath={xpath}")
                num_elements = await bounded_lookup_call(locator.count)
                if num_elements < 1:
                    raise MissingElement(selector=xpath, element_id=element_id)
                # The tag-name xpath can resolve to many repeated nodes (rich text editors,
                # repeated text). Reject it here so the next fill/read hits a classified
                # MultipleElementsFound instead of a raw Playwright strict-mode violation.
                if num_elements > 1:
                    LOG.warning(
                        "Multiple elements found with xpath fallback. Expected 1. Validation failed.",
                        num_elements=num_elements,
                        selector=xpath,
                        element_id=element_id,
                    )
                    raise MultipleElementsFound(num=num_elements, selector=xpath, element_id=element_id)

        elif num_elements > 1:
            LOG.warning(
                "Multiple elements found with css. Expected 1. Validation failed.",
                num_elements=num_elements,
                selector=css,
                element_id=element_id,
            )
            raise MultipleElementsFound(num=num_elements, selector=css, element_id=element_id)

        hash_value = self.scraped_page.id_to_element_hash.get(element_id, "")

        return SkyvernElement(locator, frame_content, element, hash_value, engine_selection=self.engine_selection)

    async def safe_get_skyvern_element_by_id(self, element_id: str) -> SkyvernElement | None:
        try:
            return await self.get_skyvern_element_by_id(element_id)
        except SkyvernPageAnalysisTimeout:
            # An unresponsive page is not an absent element: answering None would send the caller on
            # to more driver calls against a renderer that stopped answering. Fail closed instead so
            # the step ends and the next scrape's reload rung gets a chance at the page.
            raise
        except Exception:
            LOG.warning("Failed to get skyvern element by id", element_id=element_id, exc_info=True)
            return None

    def _ancestor_path(self, element_id: str) -> list[dict]:
        def _find(nodes: list[dict], ancestors: list[dict]) -> list[dict] | None:
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if node.get("id") == element_id:
                    return ancestors
                children = node.get("children")
                if isinstance(children, list):
                    result = _find(children, [*ancestors, node])
                    if result is not None:
                        return result
            return None

        tree = self.scraped_page.element_tree
        if not isinstance(tree, list):
            return []
        return _find(tree, []) or []

    async def resolve_effective_click_target(self, element: SkyvernElement) -> SkyvernElement:
        static = element.get_element_dict()
        tag_name = element.get_tag_name().lower()
        if tag_name in {InteractiveElement.A, InteractiveElement.INPUT, InteractiveElement.SELECT}:
            return element
        if tag_name == InteractiveElement.BUTTON and not static.get("hoverOnly", False):
            return element
        if static.get("interactable", False) and not static.get("hoverOnly", False):
            return element

        for ancestor in reversed(self._ancestor_path(element.get_id())):
            ancestor_id = ancestor.get("id")
            if not isinstance(ancestor_id, str) or not ancestor_id:
                continue
            if not ancestor.get("interactable", False) or ancestor.get("hoverOnly", False):
                continue
            attrs = ancestor.get("attributes")
            if not isinstance(attrs, dict):
                continue
            role = str(attrs.get("role") or "").strip().lower()
            haspopup = str(attrs.get("aria-haspopup") or "").strip().lower()
            if role != "combobox" and haspopup not in {"true", "listbox", "menu", "tree", "grid"}:
                continue
            css = self.scraped_page.id_to_css_dict.get(ancestor_id)
            if not isinstance(css, str) or not css:
                continue
            locator = element.get_frame().locator(css)
            if await bounded_lookup_call(locator.count) != 1:
                continue
            owner = SkyvernElement(
                locator,
                element.get_frame(),
                ancestor,
                self.scraped_page.id_to_element_hash.get(ancestor_id, ""),
                engine_selection=self.engine_selection,
            )
            if not await owner.is_visible():
                continue
            LOG.info(
                "Resolved decorative click target to stable composite owner",
                element_id=element.get_id(),
                owner_id=owner.get_id(),
            )
            return owner
        return element
