"""The last pre-submit page frames of a Task V3 run, persisted as artifacts when the run ends.

A submit destroys the page that held the filled form, so the frame taken immediately before a
submit-shaped action is the only artifact that shows every typed value next to its label.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import structlog

from skyvern.webeye.utils.page import mask_otp_values_in_html

LOG = structlog.get_logger(__name__)

DEFAULT_RING_SIZE = 8
MAX_HTML_BYTES = 4 * 1024 * 1024
# Per step, on the hot path before a submit: a wedged page must cost the action a bounded wait.
CAPTURE_STEP_TIMEOUT_SECONDS = 5.0

# Writes a live field's state onto its inert copy and returns whether it counts as filled; without `rule.every` only
# where the copy's attributes or text differ, since an importNode copy carries the live .value and .checked anyway.
WRITE_FIELD_STATE_JS = """(el, c, rule) => {
  if (el.tagName === 'TEXTAREA') {
    if (rule.secret(el)) { rule.hide(el, c); return false; }
    if (rule.every || c.textContent !== el.value) c.textContent = el.value;
    return !!el.value;
  }
  if (el.tagName === 'SELECT') {
    if (rule.every || el.options.length !== c.options.length
        || Array.from(el.options).some((o, j) => o.selected !== c.options[j].selected)) {
      for (let j = 0; j < el.options.length; j++) {
        const co = c.options[j];
        if (co) el.options[j].selected ? co.setAttribute('selected', '') : co.removeAttribute('selected');
      }
    }
    return !!el.value;
  }
  if (el.type === 'checkbox' || el.type === 'radio') {
    if (rule.every || el.checked !== c.hasAttribute('checked')) {
      el.checked ? c.setAttribute('checked', '') : c.removeAttribute('checked');
    }
    return el.checked;
  }
  if (rule.secret(el)) { rule.hide(el, c); return false; }
  if (el.type === 'file' || el.type === 'hidden') return false;
  const authored = c.getAttribute('value') ?? '';
  if (rule.every) c.setAttribute('value', el.value);
  else if (el.value !== authored) {
    // An untouched range, color, number or date input shows a value its attribute does not spell; assigning the
    // attribute to the copy yields what a fresh element shows.
    c.value = authored;
    if (el.value !== c.value) c.setAttribute('value', el.value);
  }
  return !!el.value;
}"""

# On a field Task V3 typed a saved secret into, so its value stays hidden when the page cuts or reformats it.
SAVED_SECRET_FIELD_ATTR = "data-skyvern-secret-field"

# The secret match deliberately over-includes (`passport`, `bypass` lose their value) because under-inclusion writes a
# plaintext password where it is kept; `autocomplete` survives a show-password toggle.
PASSWORD_SHAPED_FIELD_JS = (
    "(el) => el.type === 'password' || /password/i.test(el.getAttribute('autocomplete') || '')"
    " || /pass|pwd/i.test(el.name + ' ' + el.id)"
    f" || el.hasAttribute('{SAVED_SECRET_FIELD_ATTR}')"
)

# Serialisation carries attributes, not live state, so the live values are copied onto an INERT
# re-parse of the document (DOMParser: no browsing context, so no custom-element upgrade, no
# loads, no script) and the page the model acts on is never touched. Authored content attributes
# (hidden tokens, server-rendered values) survive as in HTML_ACTION unless the control is
# password-shaped, whose authored value is stripped too.
SERIALIZE_FORM_STATE_JS = (
    """(maxBytes) => {
  const live = document.querySelectorAll('input,textarea,select');
  const doc = new DOMParser().parseFromString(document.documentElement.outerHTML, 'text/html');
  const root = doc.documentElement;
  const copy = root.querySelectorAll('input,textarea,select');
  const out = { html: null, bytes: 0, filled: 0, shadowHosts: 0,
                iframes: document.querySelectorAll('iframe,frame').length, error: null };
  if (live.length !== copy.length) { out.error = 'reparse mismatch: ' + live.length + ' live vs ' + copy.length; return out; }
  const writeFieldState = """
    + WRITE_FIELD_STATE_JS
    + """;
  const rule = {
    every: true,
    secret: """
    + PASSWORD_SHAPED_FIELD_JS
    + """,
    hide: (el, c) => { if (el.tagName === 'TEXTAREA') c.textContent = ''; else c.removeAttribute('value'); },
  };
  for (let i = 0; i < live.length; i++) if (writeFieldState(live[i], copy[i], rule)) out.filled++;
  for (const el of document.querySelectorAll('*')) if (el.shadowRoot) out.shadowHosts++;
  for (const el of root.querySelectorAll('*')) {
    for (const a of Array.from(el.attributes)) if (a.name.startsWith('data-tv3')) el.removeAttribute(a.name);
  }
  const html = '<!DOCTYPE html>\\n' + root.outerHTML;
  out.bytes = new TextEncoder().encode(html).length;
  if (out.bytes <= maxBytes) out.html = html;
  return out;
}"""
)


@dataclass
class PreSubmitFrame:
    ordinal: int
    tool_name: str
    url: str
    captured_at: float
    html: bytes | None
    screenshot: bytes | None
    filled: int = 0
    iframes: int = 0
    shadow_hosts: int = 0
    html_skipped_bytes: int = 0
    error: str | None = None
    # A `type` that presses Enter is captured before its text lands; the flag (never the text, nor
    # its length) keeps the frame from reading as an empty form.
    pending_text: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    def html_document(self) -> bytes:
        """A skipped or failed DOM still yields a header-only document so the reason is recorded
        in-band; the ordinal, not the artifact position, pairs it with its screenshot."""
        # Both `-->` and `--!>` close an HTML comment, and url/error carry page-influenced text.
        url = self.url.replace("--", "-&#45;")
        error = self.error.replace("--", "-&#45;") if self.error is not None else None
        header = (
            f"<!-- skyvern pre_submit_frame ordinal={self.ordinal} tool={self.tool_name} "
            f"captured_at={self.captured_at:.3f} filled={self.filled} iframes={self.iframes} "
            f"shadow_hosts={self.shadow_hosts} dom_skipped_bytes={self.html_skipped_bytes} "
            f"pending_text={int(self.pending_text)} error={error!r} url={url!r} -->\n"
        )
        return header.encode("utf-8") + (self.html or b"")


def is_run_sampled(run_key: str, sample_rate: float) -> bool:
    """Deterministic per run, so a run's arm can be derived offline from its id alone."""
    if sample_rate >= 1.0:
        return True
    if sample_rate <= 0.0:
        return False
    bucket = int(hashlib.sha256(run_key.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return bucket < sample_rate


class CapturePage(Protocol):
    @property
    def url(self) -> str: ...

    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...

    async def screenshot(self, **kwargs: Any) -> bytes: ...


async def pre_submit_screenshot(page: CapturePage) -> bytes:
    """A forensic frame needs no determinism: the defaults fast-forward in-flight transitions
    (firing `transitionend`) and write an inline caret style onto focused inputs."""
    return await page.screenshot(
        animations="allow", caret="initial", full_page=False, timeout=CAPTURE_STEP_TIMEOUT_SECONDS * 1000
    )


def hide_url_query(url: str) -> str:
    """`url` as shown with its query hidden: a nonempty query appears only as `?…`, the same for every query."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted>"
    return urlunsplit(parts._replace(query="…")) if parts.query else url


class UrlDisplay:
    """The run's URL display, bound by the V3 browser tools once they are built, so a frame header shows a URL the way
    tool results do: `sampler` reads a page's URL with the document it belongs to, `rule` shows it, and `closer`
    releases what the tools hold for the run. Until a rule is bound, a URL is shown with its query hidden."""

    def __init__(self) -> None:
        self.rule: Callable[[Any, str, str | None], Awaitable[str]] | None = None
        self.sampler: Callable[[Any], tuple[str, str]] | None = None
        self.closer: Callable[[], Awaitable[None]] | None = None

    def sample(self, page: Any) -> tuple[str, str | None]:
        # Without a sampler no document is bound, and an unbound rule shows the URL without its query anyway.
        return (page.url, None) if self.sampler is None else self.sampler(page)

    async def __call__(self, page: Any, url: str, document: str | None = None) -> str:
        return hide_url_query(url) if self.rule is None else await self.rule(page, url, document)

    async def close(self) -> None:
        """Unbinds the tools first, so a URL shown after close loses its query, then releases what they held; closing
        again does nothing."""
        closer = self.closer
        self.rule = self.sampler = self.closer = None
        if closer is not None:
            await closer()


class PreSubmitCaptureRing:
    def __init__(
        self,
        page_provider: Callable[[], Awaitable[CapturePage | None]],
        screenshot: Callable[[CapturePage], Awaitable[bytes]] | None,
        *,
        size: int = DEFAULT_RING_SIZE,
        max_html_bytes: int = MAX_HTML_BYTES,
        step_timeout_seconds: float = CAPTURE_STEP_TIMEOUT_SECONDS,
        display_url: UrlDisplay | None = None,
    ) -> None:
        """`screenshot(page)` shoots the SAME page object the DOM came from, so the pair is one frame. `display_url`,
        when given, decides how the header shows the captured page's URL."""
        self._page_provider = page_provider
        self._screenshot = screenshot
        self._display_url = display_url
        # No in-loop selection: every kept frame persists and the offline query picks the pre-submit
        # one, so the terminal frame survives at most `size - 1` later submit-shaped actions.
        self._frames: deque[PreSubmitFrame] = deque(maxlen=size)
        self._max_html_bytes = max_html_bytes
        self._step_timeout = step_timeout_seconds
        self._captured = 0
        self._persisted = False

    @property
    def frames(self) -> list[PreSubmitFrame]:
        """The last `size` frames in capture order."""
        return list(self._frames)

    @property
    def captured(self) -> int:
        return self._captured

    async def _capture_screenshot(self, page: CapturePage, tool_name: str) -> bytes | None:
        if self._screenshot is None:
            return None
        try:
            async with asyncio.timeout(self._step_timeout):
                return await self._screenshot(page)
        except Exception:
            LOG.warning("taskv3 pre-submit screenshot failed", tool=tool_name, exc_info=True)
            return None

    async def capture(self, tool_name: str, args: dict[str, Any]) -> None:
        if self._persisted:
            return
        page = await self._page_provider()
        if page is None:
            return
        started = time.monotonic()
        url = ""
        document = None
        try:
            # The URL and the document it belongs to, read together, so a later document at the same address cannot
            # stand in for this one when the header shows it.
            url, document = self._display_url.sample(page) if self._display_url is not None else (page.url, None)
        except Exception:
            pass
        if url and self._display_url is not None:
            try:
                async with asyncio.timeout(self._step_timeout):
                    url = await self._display_url(page, url, document)
            except Exception as exc:
                # The exception text can quote the URL, so only its type is logged.
                url = hide_url_query(url)
                LOG.warning("taskv3 pre-submit URL display failed", tool=tool_name, error_type=type(exc).__name__)
        html: bytes | None = None
        skipped = 0
        filled = 0
        iframes = 0
        shadow_hosts = 0
        error: str | None = None
        async with asyncio.TaskGroup() as reads:
            shot = reads.create_task(self._capture_screenshot(page, tool_name))
            try:
                async with asyncio.timeout(self._step_timeout):
                    serialized = await page.evaluate(SERIALIZE_FORM_STATE_JS, self._max_html_bytes)
                if not isinstance(serialized, dict) or serialized.get("error"):
                    raise RuntimeError(f"serialisation failed: {serialized!r}")
                filled = int(serialized.get("filled") or 0)
                iframes = int(serialized.get("iframes") or 0)
                shadow_hosts = int(serialized.get("shadowHosts") or 0)
                if serialized.get("html") is None:
                    # Oversized: the DOM never crossed the browser boundary, only its size did.
                    skipped = int(serialized.get("bytes") or 0)
                else:
                    html = mask_otp_values_in_html(str(serialized["html"])).encode("utf-8")
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:500]
                LOG.warning("taskv3 pre-submit DOM capture failed", tool=tool_name, exc_info=True)
        screenshot = shot.result()
        if html is None and screenshot is None:
            return
        self._captured += 1
        frame = PreSubmitFrame(
            ordinal=self._captured,
            tool_name=tool_name,
            url=url,
            captured_at=time.time(),
            html=html,
            screenshot=screenshot,
            filled=filled,
            iframes=iframes,
            shadow_hosts=shadow_hosts,
            html_skipped_bytes=skipped,
            error=error,
            pending_text=tool_name == "type" and bool(args.get("text")),
            meta={"selector": args.get("selector")},
        )
        self._frames.append(frame)
        LOG.info(
            "taskv3 pre-submit frame captured",
            tool=tool_name,
            ordinal=self._captured,
            html_bytes=len(html) if html is not None else 0,
            html_skipped_bytes=skipped,
            error=error,
            filled=filled,
            iframes=iframes,
            screenshot_bytes=len(screenshot) if screenshot is not None else 0,
            capture_seconds=round(time.monotonic() - started, 3),
        )

    async def persist(
        self,
        write: Callable[[str, bytes], Awaitable[str | None]],
    ) -> int:
        """`write(kind, data)` stores one artifact (`kind` is "html" or "screenshot") and returns its id.
        Each frame writes its HTML then its screenshot, NEWEST frame first so a write budget that runs
        out drops the frames farthest from the submit; never raises."""
        if self._persisted:
            return 0
        self._persisted = True
        written = 0
        frames = self.frames
        for frame in reversed(frames):
            try:
                if await write("html", frame.html_document()) is not None:
                    written += 1
            except Exception:
                LOG.warning("taskv3 pre-submit HTML persist failed", ordinal=frame.ordinal, exc_info=True)
            if frame.screenshot is not None:
                try:
                    if await write("screenshot", frame.screenshot) is not None:
                        written += 1
                except Exception:
                    LOG.warning("taskv3 pre-submit screenshot persist failed", ordinal=frame.ordinal, exc_info=True)
        LOG.info(
            "taskv3 pre-submit frames persisted",
            frames=len(frames),
            captured=self._captured,
            artifacts=written,
            dom_skipped=sum(1 for f in frames if f.html is None),
        )
        return written
