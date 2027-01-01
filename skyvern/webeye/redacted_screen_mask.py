"""Black bars over the values of inputs marked ``redacted`` and over passwords Task V3 made, drawn on the live page.

Screenshots, the recording and the live view are pictures of that page; the model still reads the page text.
"""

import asyncio
import contextlib
import dataclasses
import functools
import re
import secrets
import urllib.parse
import weakref
from collections.abc import AsyncIterator, Hashable, Iterable, Iterator
from typing import cast

import structlog
from playwright.async_api import BrowserContext, CDPSession, ElementHandle, Frame, Locator, Page

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.credential_site_policy import origin_of, site_of
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.redacted_input_values import (
    WHOLE_TEXT_MARK,
    redacted_value_pattern_source,
    redacted_values_sent,
)
from skyvern.utils.redacted_value_parts import with_value_parts
from skyvern.webeye.browser_object_predicates import is_page_like
from skyvern.webeye.utils.page import (
    SECRET_VISUAL_MASK_SCRIPT,
    apply_secret_visual_mask_to_active_element,
    apply_secret_visual_mask_to_locator,
)

LOG = structlog.get_logger()

_INSTALL_TIMEOUT_SECONDS = 5
_WORLD_NAME = "redacted_cover"
# Chromium refuses a regex with too many pieces in a row ("Stack overflow"), and the site would then get no cover at
# all. The shortest one that it refused had 56,000 signs, for a text of single letters.
_LONGEST_REGEX = 30_000
# Where a very long text can be cut: at a space, between two signs, or else at a single sign, which stays readable.
_GAP_RES = (
    re.compile(r"\s+"),
    re.compile(r"(?<=[^A-Za-z0-9])(?=[^A-Za-z0-9])"),
    re.compile(r"[^A-Za-z0-9_]"),
)


def _site(url: str | None) -> Hashable | None:
    # A sandboxed or data: document reports the origin "null", and a blob: URL made by one reads "null/…". Those
    # belong to no site, and must not share one.
    if url is None or url.partition("/")[0] == "null":
        return None
    # A host with no registrable domain, such as localhost or a bare IP, is a site of its own.
    try:
        return site_of(url) or origin_of(url)
    except Exception:
        return None


def _halves(text: str) -> list[str]:
    """A very long text in two. Cut where no word or number touches the other half, both halves are found. Not near an
    end of the text: a half such as "Name:" stands all over a page."""
    for gaps in _GAP_RES:
        for gap in gaps.finditer(text, len(text) // 3, len(text) * 2 // 3):
            return [text[: gap.start()], text[gap.end() :]]
    return [text]


@dataclasses.dataclass
class _Cover:
    # A name of its own per browser, so pages cannot tell these runs by a fixed highlight name.
    name: str = dataclasses.field(default_factory=lambda: f"h{secrets.token_hex(4)}")
    values: frozenset[str] = frozenset()
    # The passwords v3 made stay covered for as long as the browser is open here, whichever run uses it next.
    made: frozenset[str] = frozenset()
    # Per site, each value the run sent there with the text that carried it. A site is covered for that text
    # only: a cover that knew more would tell a page which of the guesses it plants are right.
    given: dict[Hashable, set[tuple[str, str]]] = dataclasses.field(default_factory=dict)

    def give(self, url: str | None, sent: set[tuple[str, str]]) -> bool:
        site = _site(url)
        if site is None or sent <= self.given.get(site, set()):
            return False
        self.given.setdefault(site, set()).update(sent)
        return True

    def source(self, url: str | None) -> str | None:
        """One regex a line, several when the run typed a long list into the site."""
        texts = {
            text + WHOLE_TEXT_MARK if value.endswith(WHOLE_TEXT_MARK) else text
            for value, text in self.given.get(_site(url), ())
            if value in self.values
        }
        return "\n".join(self._regexes(sorted(texts))) or None

    def _regexes(self, texts: list[str]) -> Iterator[str]:
        source = self._regex(set(texts))
        if not source:
            return
        if len(source) > _LONGEST_REGEX:
            texts = texts if len(texts) > 1 else _halves(*texts)
            if middle := len(texts) // 2:
                yield from self._regexes(texts[:middle])
                yield from self._regexes(texts[middle:])
                return
        yield source

    def _regex(self, texts: set[str]) -> str | None:
        source = redacted_value_pattern_source(texts)
        made = "|".join(map(re.escape, sorted(texts & self.made, key=len, reverse=True)))
        if not source or not made:
            return source
        # A made password is no word of a language, so it is also found where a letter or a digit touches it.
        return f"(?:{source}|(?={made}))(?=({made})|)"


_covers: weakref.WeakKeyDictionary[BrowserContext, _Cover] = weakref.WeakKeyDictionary()

# Run in each document after it commits, not as an init script: bot detection picks up init scripts. It runs in a
# script world of its own, so the values and the pattern never enter the world the page's scripts run in.
_BARS_SCRIPT = """
(config) => {
  if (globalThis.cover) {
    // A document already running this takes the new values here, so it is set up only once.
    if (globalThis.cover.readsLines) return globalThis.cover(config);
    // An earlier release left its cover here, which reads all lines as one regex. It is switched off.
    globalThis.cover({ name: config.name, source: null });
  }
  if (!config.source || !window.CSS || !CSS.highlights || !("adoptedStyleSheets" in document)) return;
  const name = config.name;
  // Screen only, so a page printed to PDF is left as the page made it.
  const css = `@media screen { ::highlight(${name}) { color: #000; background-color: #000; } }`;
  let source;
  let patterns;
  // Skyvern puts this attribute on a field it is about to type a value into. It follows the newest name, since a
  // later connection to the same browser marks fields with a name of its own.
  let held;
  let fields = [];
  let printing = false;
  const configure = (next) => {
    // A field marked under an earlier name would no longer be found, and would keep its dots for good.
    if (held && held !== `data-${next.name}`) {
      for (const field of fields) {
        field.removeAttribute(held);
        begun.delete(field);
        hide(field, false);
      }
    }
    source = next.source;
    patterns = (source || "(?!)").split("\\n").map((line) => new RegExp(line, "gi"));
    held = `data-${next.name}`;
  };
  const cover = (next) => {
    configure(next);
    scan();
  };
  globalThis.cover = Object.assign(cover, { readsLines: true });
  const print = (on) => (event) => {
    if (!event.isTrusted) return;
    printing = on;
    fields.forEach(check);
  };
  const beforePrint = print(true);
  const afterPrint = print(false);
  const inline = new Set(
    `A ABBR B BDI BDO CITE CODE DATA DEL DFN EM FONT I INS KBD LABEL MARK
     Q S SAMP SMALL SPAN STRONG SUB SUP TIME U VAR WBR`.split(/\\s+/)
  );
  const sheets = new Map();
  const hidden = new WeakMap();
  const before = new WeakMap();
  // The text that took the mark off a field. While more is typed there, it can be the beginning of a longer value.
  const begun = new WeakMap();
  let quietUntil = 0;
  let waiting = false;

  const watch = (root) => {
    if (sheets.has(root)) return;
    sheets.set(root, null);
    new MutationObserver((changes) => {
      // The scan that finds a new field can be held back, so the field joins the known ones here.
      for (const { addedNodes } of changes) {
        for (const node of addedNodes) {
          if (node.nodeType !== Node.ELEMENT_NODE) continue;
          if (node.matches("input, textarea")) fields.push(node);
          for (const field of node.querySelectorAll("input, textarea")) fields.push(field);
        }
      }
      request();
    }).observe(root, { subtree: true, childList: true, characterData: true });
  };
  const adopt = (root) => {
    let sheet = sheets.get(root);
    if (!sheet) {
      sheet = new CSSStyleSheet();
      sheet.replaceSync(css);
      sheets.set(root, sheet);
    }
    if (!root.adoptedStyleSheets.includes(sheet)) root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
  };
  // joined[i] says only inline elements lie between text node i and the one before it, so they read as one run.
  const collect = (root, nodes, joined, fields) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    let apart = true;
    for (let node; (node = walker.nextNode()); ) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (["SCRIPT", "STYLE", "NOSCRIPT"].includes(node.parentNode && node.parentNode.nodeName)) continue;
        let run = !apart;
        for (let up = run && nodes[nodes.length - 1].parentNode; up && !up.contains(node); up = up.parentNode) {
          if (!inline.has(up.nodeName)) run = false;
        }
        nodes.push(node);
        joined.push(run);
        apart = false;
        continue;
      }
      if (!inline.has(node.nodeName)) apart = true;
      if (["INPUT", "TEXTAREA", "SELECT"].includes(node.nodeName) || node.hasAttribute(held)) fields.push(node);
      if (node.shadowRoot) {
        watch(node.shadowRoot);
        collect(node.shadowRoot, nodes, joined, fields);
      }
    }
  };
  const hide = (field, on) => {
    // Dots also change what innerText returns, which a site can send as an editable area's text, so only a
    // control, which is read through its value, is dotted.
    const [property, value] = ["INPUT", "TEXTAREA"].includes(field.nodeName)
      ? ["-webkit-text-security", "disc"]
      : ["filter", "blur(max(8px, 0.5em))"];
    if (on) {
      if (!hidden.has(field)) {
        hidden.set(field, [field.style.getPropertyValue(property), field.style.getPropertyPriority(property)]);
      }
      field.style.setProperty(property, value, "important");
    } else if (hidden.has(field)) {
      field.style.setProperty(property, ...hidden.get(field));
      hidden.delete(field);
    }
  };
  // Letters and digits only: a site can put signs between them while somebody types.
  const letters = (text) => text.replace(/[^\\p{L}\\p{N}]/gu, "");
  const grew = (earlier, now) => {
    let same = 0;
    while (same < earlier.length && earlier[same] === now[same]) same++;
    return now.length >= earlier.length && now.endsWith(earlier.slice(same));
  };
  const check = (field) => {
    const control = ["INPUT", "TEXTAREA", "SELECT"].includes(field.nodeName);
    let shown = control ? field.value : field.textContent;
    if (field.nodeName === "SELECT") {
      // A list box shows every option; a closed dropdown shows the selected one.
      const options = field.multiple || field.size > 1 ? field.options : field.selectedOptions;
      // An option's label attribute is shown in place of its text.
      shown = Array.from(options, (option) => option.label).join("\\n");
    }
    const match = patterns.some((pattern) => shown.search(pattern) >= 0);
    if (field.hasAttribute(held)) {
      // The mark is for text still being typed, so it stays until the text has changed from what was there when it
      // went on: a match before that is the old text, which the write may clear first.
      if (!before.has(field)) before.set(field, shown);
      if (shown !== before.get(field)) before.set(field, null);
      // A field's own match keeps it dotted from here, so one reused for other text is shown again. An editable
      // area keeps the mark, as a match on a name's first word would show the next word half typed.
      if (control && match && before.get(field) === null) {
        field.removeAttribute(held);
        before.delete(field);
        begun.set(field, shown);
      }
    }
    if (begun.has(field)) {
      const focused = field.getRootNode().activeElement === field;
      if (!focused || !grew(letters(begun.get(field)), letters(shown))) begun.delete(field);
    }
    const marked = source && (begun.has(field) || field.hasAttribute(held));
    hide(field, !printing && ((control && match) || marked));
  };

  // ponytail: every change rescans the whole document, held back to a fifth of the time when scans are slow;
  // rescan only the changed subtrees if heavy pages show a cost.
  const scan = () => {
    const began = performance.now();
    const nodes = [];
    const joined = [];
    fields = [];
    watch(document);
    // document.open() drops a document's listeners; adding the same listener twice does nothing.
    document.addEventListener("input", request, true);
    document.addEventListener("change", request, true);
    document.addEventListener("click", request, true);
    addEventListener("beforeprint", beforePrint);
    addEventListener("afterprint", afterPrint);
    if (document.documentElement) collect(document.documentElement, nodes, joined, fields);
    const highlight = new Highlight();
    // Matched twice: with a line break between all text nodes, so neighbours stay separate words, and with none
    // inside a run of inline elements, so a value with part of it in bold still matches.
    for (const runs of joined.includes(true) ? [false, true] : [false]) {
      const starts = [];
      let text = "";
      nodes.forEach((node, index) => {
        if (index && !(runs && joined[index])) text += "\\n";
        starts.push(text.length);
        text += node.data;
      });
      const matches = patterns.flatMap((pattern) => [...text.matchAll(pattern)]);
      let first = 0;
      for (const match of matches.sort((one, other) => one.index - other.index)) {
        const end = match.index + Math.max(...match.slice(1).map((value) => (value || "").length));
        while (first + 1 < nodes.length && starts[first + 1] <= match.index) first++;
        let last = first;
        while (last + 1 < nodes.length && starts[last + 1] < end) last++;
        const range = new Range();
        range.setStart(nodes[first], Math.min(match.index - starts[first], nodes[first].length));
        range.setEnd(nodes[last], Math.min(end - starts[last], nodes[last].length));
        highlight.add(range);
        adopt(nodes[first].getRootNode());
      }
    }
    if (highlight.size) CSS.highlights.set(name, highlight);
    else CSS.highlights.delete(name);
    fields.forEach(check);
    quietUntil = performance.now() + 4 * (performance.now() - began);
  };
  // Assigning .value fires no event, so the text fields are read again before each paint: a value a script copies into
  // another field is covered before a picture can show it.
  const read = () => {
    if (source) for (const field of fields) if (field.nodeName !== "SELECT") check(field);
    requestAnimationFrame(read);
  };
  function request() {
    if (waiting) return;
    const wait = quietUntil - performance.now();
    if (wait <= 0) return scan();
    waiting = true;
    setTimeout(() => {
      waiting = false;
      scan();
    }, wait);
  }
  configure(config);
  scan();
  requestAnimationFrame(read);
  // attachShadow() on an element already in the page fires no mutation, so every element is checked for a new open
  // shadow root on the timer below.
  const grown = () => {
    for (const root of sheets.keys()) {
      // A scan starts at the document, so it never gets to a tree that has left the page.
      if (!root.isConnected) continue;
      for (const element of root.querySelectorAll("*")) {
        if (element.shadowRoot && !sheets.has(element.shadowRoot)) return true;
      }
    }
    return false;
  };
  // ponytail: a new shadow root and a list are read twice a second, so the recording can show a value there for up to
  // half a second; cover_before_picture() reads them right before a run takes a picture for its model.
  setInterval(() => {
    if (!source) return;
    if (grown()) request();
    else fields.forEach(check);
  }, 500);
}
"""

# Run in the page's own script world, which shares only the DOM with the cover's, so the field is marked for the
# cover to dot. The cover undoes its own dots for printing, which the mask on a secret's field does not.
_HOLD_SCRIPT = """
(element, attribute) => {
  // Text aimed at a label, or at something inside one, lands in the control the label names.
  if (!element.isContentEditable && !["INPUT", "TEXTAREA", "SELECT"].includes(element.nodeName)) {
    const label = element.closest("label");
    if (label && label.control) element = label.control;
  }
  // The body is active when nothing has focus.
  if (!["BODY", "HTML"].includes(element.nodeName)) element.setAttribute(attribute, "");
}
"""

# These run in the cover's script world, where a page cannot change what they read. Open shadow roots are followed,
# as they leave only their host active in the document.
_ORIGIN_SCRIPT = "() => self.origin"
_ACTIVE_SCRIPT = """
function () {
  let element = (this instanceof ShadowRoot ? this : document).activeElement;
  while (element && element.shadowRoot && element.shadowRoot.activeElement) element = element.shadowRoot.activeElement;
  return element;
}
"""
_MARK_SCRIPT = """
function (attribute) {
  if (this.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(this.nodeName)) this.setAttribute(attribute, "");
}
"""


async def _frames(session: CDPSession) -> list[dict]:
    nodes = [(await session.send("Page.getFrameTree"))["frameTree"]]
    for node in nodes:
        nodes.extend(node.get("childFrames", ()))
    return [node["frame"] for node in nodes]


async def _call(
    session: CDPSession,
    frame_id: str,
    function: str,
    argument: object = None,
    by_value: bool = True,
    on: dict | None = None,
) -> dict:
    """Call ``function`` in the cover's world of a frame, with the node ``on`` as its ``this`` if there is one."""
    world = await session.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": _WORLD_NAME})
    where = {"executionContextId": world["executionContextId"]}
    if on is not None:
        node = await session.send("DOM.resolveNode", {"backendNodeId": on["backendNodeId"], **where})
        where = {"objectId": node["object"]["objectId"]}
    return await session.send(
        "Runtime.callFunctionOn",
        {
            "functionDeclaration": function,
            **where,
            "arguments": [{"value": argument}],
            "returnByValue": by_value,
        },
    )


async def _active_element(session: CDPSession, frame_id: str, closed_root: dict | None) -> str | None:
    """The id of the element that is active in a frame's document, or inside a closed shadow root in it."""
    active = await _call(session, frame_id, _ACTIVE_SCRIPT, by_value=False, on=closed_root)
    return active["result"].get("objectId")


async def _origin(session: CDPSession, frame: dict) -> str | None:
    origin = frame.get("securityOrigin")
    if _site(origin) is None:
        # CDP reads the origin off the URL, which a blank or srcdoc document does not carry, so the document is
        # asked. A sandboxed or data: document answers "null": it belongs to no site and is left uncovered.
        with contextlib.suppress(Exception):
            origin = (await _call(session, frame["id"], _ORIGIN_SCRIPT)).get("result", {}).get("value")
    return origin


async def _draw(session: CDPSession, frame: dict, cover: _Cover, lift: bool = False) -> None:
    origin = await _origin(session, frame)
    if not lift and cover.source(origin) is None:
        return
    # The source is read here: another run sharing the browser can have changed it meanwhile.
    result = await _call(session, frame["id"], _BARS_SCRIPT, {"name": cover.name, "source": cover.source(origin)})
    if "exceptionDetails" in result:
        # The error's text can quote the pattern, which is made of the values, so only its kind is kept.
        LOG.warning(
            "The on-screen cover for redacted input values failed in a page",
            error=result["exceptionDetails"].get("exception", {}).get("className"),
        )


async def _draw_bars(browser_context: BrowserContext, frame: Frame, lift: bool = False, picture: bool = False) -> None:
    cover = _covers[browser_context]
    if not lift and not (cover.values and cover.given):
        return
    try:
        async with asyncio.timeout(_INSTALL_TIMEOUT_SECONDS):
            try:
                # A frame in a process of its own has its own session; every other frame is reached through its page's.
                session = await browser_context.new_cdp_session(frame)
            except Exception:
                if picture and frame.parent_frame:
                    # The picture's page is drawn too, and this frame with it.
                    return
                session = await browser_context.new_cdp_session(frame.page)
            try:
                for node in await _frames(session):
                    await _draw(session, node, cover, lift)
            finally:
                with contextlib.suppress(Exception):
                    await session.detach()
    except TimeoutError:
        LOG.warning("Timed out covering redacted input values in a page")
    except Exception as error:
        # A frame that navigates again or closes mid-call gets its bars from the next navigation event.
        LOG.debug("Could not draw redacted-value bars in a frame", error=type(error).__name__)


async def _draw_everywhere(browser_context: BrowserContext, lift: bool = False, blank: bool = True) -> None:
    await asyncio.gather(
        *(
            _draw_bars(browser_context, frame, lift)
            for page in browser_context.pages
            for frame in page.frames
            if blank or frame.url != "about:blank"
        )
    )


async def cover_before_picture(page: Page) -> None:
    """Call right before a run takes a picture of ``page`` for its model. All its documents are read again first, so a
    value that a script has just put into a field, a list or the text is covered in that picture."""
    with contained_effect("cover before a picture"):
        if page.context in _covers:
            await asyncio.gather(*(_draw_bars(page.context, frame, picture=True) for frame in page.frames))


def _watch_page(browser_context: BrowserContext, page: Page) -> None:
    page.on("framenavigated", functools.partial(_draw_bars, browser_context))


async def _cover(browser_context: BrowserContext, values: frozenset[str], keep_previous: bool = False) -> None:
    made = frozenset(skyvern_context.new_account_passwords().values())
    if not settings.ENABLE_SECRET_VISUAL_MASKING:
        values = made = frozenset()
    cover = _covers.get(browser_context)
    if cover is None:
        cover = _covers[browser_context] = _Cover()
        browser_context.on("page", functools.partial(_watch_page, browser_context))
        for page in browser_context.pages:
            _watch_page(browser_context, page)
        # Pages already open belong to a browser an earlier connection used, which can have left its cover in them.
        await _draw_everywhere(browser_context, lift=True, blank=False)
    cover.made |= made
    values |= cover.made
    if keep_previous:
        values |= cover.values
    if values != cover.values:
        cover.values = values
        await _draw_everywhere(browser_context, lift=True)


async def mask_redacted_values_on_screen(
    browser_context: BrowserContext, run_ids: Iterable[str | None] = (), *, keep_previous: bool = False
) -> None:
    """Set the browser's redacted values to those of ``run_ids`` and the current run; ``keep_previous`` only adds.
    A value is covered on a site once the run has typed it there or opened it in a URL there.
    """
    try:
        context = skyvern_context.current()
        if context is not None:
            run_ids = (*run_ids, context.workflow_run_id, context.root_workflow_run_id)
        values = frozenset[str]().union(
            *(with_value_parts(app.WORKFLOW_CONTEXT_MANAGER.redacted_values_for_run(run_id)) for run_id in run_ids)
        )
        await _cover(browser_context, values, keep_previous)
    except Exception:
        LOG.warning("Failed to cover redacted input values on screen", exc_info=True)


@contextlib.asynccontextmanager
async def _reach(page: Page) -> AsyncIterator[dict[str, tuple[CDPSession, dict]]]:
    """Each frame of ``page`` by its id, with a session that reaches it. The first one is the page's own."""
    sessions: list[CDPSession] = []

    async def open_session(target: Page | Frame) -> list[tuple[CDPSession, dict]]:
        session = await page.context.new_cdp_session(target)
        sessions.append(session)
        return [(session, frame) for frame in await _frames(session)]

    try:
        # Only the page and frames in a process of their own have a session. All at once: one after the other, many
        # frames on a slow connection would use up the caller's time.
        children = [child for child in page.frames if child is not page.main_frame]
        own, *others = await asyncio.gather(*map(open_session, (page, *children)), return_exceptions=True)
        if isinstance(own, BaseException):
            raise own
        found = [own, *(frames for frames in others if not isinstance(frames, BaseException))]
        yield {frame["id"]: (session, frame) for frames in found for session, frame in frames}
    finally:
        await asyncio.gather(*(session.detach() for session in sessions), return_exceptions=True)


async def _find_focus(
    reach: dict[str, tuple[CDPSession, dict]], into_closed: bool = False
) -> tuple[list[tuple[CDPSession, dict]], str | None] | None:
    """The frames from the page down to the one the keys will go to, and the id of its active element. None if unclear:
    a frame cannot be reached, or a closed shadow root can hide one and ``into_closed`` is off."""
    path = []
    # A document whose focus is inside one of its frames has that frame's element active, so the chain is
    # followed down from the top page. hasFocus() is wrong in a frame in another process once another tab has
    # opened, and a frame in design mode has an editable element active without the focus.
    frame_id = next(iter(reach))
    while frame_id in reach:
        session, frame = reach[frame_id]
        path.append((session, frame))
        element = closed_root = None
        while active := await _active_element(session, frame_id, closed_root):
            element = active
            node = (await session.send("DOM.describeNode", {"objectId": element}))["node"]
            closed_root = next((r for r in node.get("shadowRoots", ()) if r.get("shadowRootType") == "closed"), None)
            if closed_root is None:
                break
            if not into_closed:
                return None
        if element is None:
            return path, None
        # A document's root element reports that document's own frame, which is not a step down. A page can
        # make a frame element its root, and the keys then go into that frame, which this cannot name.
        inner_id = node.get("frameId")
        if inner_id is None or (inner_id == frame_id and node.get("localName") == "html"):
            return path, element
        if inner_id == frame_id:
            return None
        frame_id = inner_id
    return None


async def focused_address(page: Page) -> str | None:
    """The address of the document the keys will go to, or None if the focus is in a frame that cannot be named."""
    try:
        async with asyncio.timeout(_INSTALL_TIMEOUT_SECONDS), _reach(page) as reach:
            if (focus := await _find_focus(reach, into_closed=True)) is None:
                return None
            origin = None
            for session, frame in reversed(focus[0]):
                origin = await _origin(session, frame)
                # A sandboxed srcdoc document has no site of its own; the document that holds it wrote it.
                if _site(origin) or not frame["url"].startswith("about:"):
                    break
            return origin or ""
    except Exception as error:
        LOG.warning("Could not tell which frame has the focus", error=type(error).__name__)
        return None


async def _cover_focused(page: Page, cover: _Cover, sent: set[tuple[str, str]]) -> None:
    """Give ``sent`` to the site of the frame the keys will go to and mark its focused field; to no site if unclear."""
    async with _reach(page) as reach:
        focus = await _find_focus(reach)
        if focus is None or focus[1] is None:
            return
        path, element = focus
        session, frame = path[-1]
        if cover.give(await _origin(session, frame), sent):
            await _draw_everywhere(page.context)
        # Hidden before the first key, so the value never shows half typed.
        await session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": element,
                "functionDeclaration": _MARK_SCRIPT,
                "arguments": [{"value": f"data-{cover.name}"}],
            },
        )
        await _draw(session, frame, cover)


async def _cover_new_account_password(
    realm: Page | Frame | None, target: str | Locator | ElementHandle | None, text: str
) -> None:
    """Cover the field that is about to receive a password v3 made, whatever the run's Mask Secrets setting.
    The dots stay when the page turns a password box into plain text."""
    if not settings.ENABLE_SECRET_VISUAL_MASKING or not skyvern_context.holds_new_account_password(text):
        return
    if isinstance(target, str):
        target = cast(Page, realm).locator(target).first
    if target is None:
        await apply_secret_visual_mask_to_active_element(cast(Page, realm), skip_password_input=False)
    elif hasattr(target, "wait_for"):
        await apply_secret_visual_mask_to_locator(cast(Locator, target), timeout=settings.BROWSER_ACTION_TIMEOUT_MS)
    else:
        await cast(ElementHandle, target).evaluate(SECRET_VISUAL_MASK_SCRIPT)


async def cover_typed_redacted_values(
    realm: Page | Frame | None, target: str | Locator | ElementHandle | None, text: str
) -> None:
    """Call before ``text`` is typed into ``target``, or into whatever has focus when it is None.
    ``realm`` is the page or frame a selector is read in, and can be None for a locator.
    """
    with contained_effect("new account password cover"):
        await _cover_new_account_password(realm, target, text)
    try:
        if realm is None:
            realm = cast(Locator, target).page
        page = realm if is_page_like(realm) else realm.page
        made = {value for value in skyvern_context.new_account_passwords().values() if value in text}
        if made:
            await _cover(page.context, frozenset(), keep_previous=True)
        cover = _covers.get(page.context)
        sent = cover and redacted_values_sent(text, cover.values) | {(value, value) for value in made & cover.values}
        if not cover or not sent:
            return
        async with asyncio.timeout(_INSTALL_TIMEOUT_SECONDS):
            if target is None:
                await _cover_focused(page, cover, sent)
                return
            field = frame = None
            with contextlib.suppress(Exception):
                if isinstance(target, str):
                    field = await realm.query_selector(target)
                else:
                    field = await target.element_handle() if hasattr(target, "element_handle") else target
                frame = await field.owner_frame()
            # A field that is not there says nothing about which site would get the text.
            if not field or not frame:
                return
            # Keys sent to a frame element go to whatever has the focus in the document it holds.
            if await field.content_frame():
                return
            # A blank or srcdoc document belongs to the frame that holds it and a blob: URL names the origin that
            # made it. A data: document belongs to no site.
            blank = frame.url.startswith("about:")
            while frame.parent_frame and frame.url.startswith("about:"):
                frame = frame.parent_frame
            # Another site can have made a blank document. Its own answer is read in the page's world, where it can
            # be changed, so it only ever takes the text away from the frame that holds it.
            holder = frame.url.removeprefix("blob:")
            if blank and _site(await field.evaluate("() => self.origin")) != _site(holder):
                return
            if cover.give(holder, sent):
                await _draw_everywhere(page.context)
            # Hidden before the first key, so the value never shows half typed.
            await field.evaluate(_HOLD_SCRIPT, f"data-{cover.name}")
            await _draw_bars(page.context, frame)
    except Exception as error:
        # The error's text can quote what was typed, so only its kind is kept.
        LOG.warning("Failed to cover a redacted input value before typing it", error=type(error).__name__)


def cover_opened_redacted_values(page: Page, url: str) -> None:
    """Call before Skyvern opens ``url`` in ``page``; the page gets its cover when the navigation commits."""
    try:
        cover = _covers.get(page.context)
        if cover:
            cover.give(url, redacted_values_sent(urllib.parse.unquote_plus(url), cover.values))
    except Exception as error:
        LOG.warning("Failed to cover a redacted input value in a URL", error=type(error).__name__)
