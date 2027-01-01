import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser

import httpx
from bs4.builder import HTMLTreeBuilder

from skyvern.forge.request_privacy import private_logging_scope
from skyvern.forge.sdk.api.email import (
    _EXCESS_BLANK_LINES,
    _INLINE_WHITESPACE,
    _LINE_BREAK_HTML_TAGS,
    _NON_TEXT_HTML_TAGS,
)
from skyvern.forge.sdk.integrations.google.client import is_rate_limit_reason
from skyvern.forge.sdk.integrations.http import RETRYABLE_STATUSES, ProviderAPIError
from skyvern.services.email.response_limits import EMAIL_MAX_RETAINED_BODY_BYTES
from skyvern.utils.strings import escape_ampersands

try:
    from opentelemetry.instrumentation import utils as instrumentation
except ModuleNotFoundError as exc:
    # The standalone server can install the API without the instrumentation package.
    if exc.name != "opentelemetry.instrumentation":
        raise
    instrumentation = None

# Leave time for credentials, access checks and processing within a 90-second request budget.
ADDRESSED_SEARCH_TIMEOUT_SECONDS = 55


@dataclass(frozen=True)
class AddressedMessage:
    received_at: datetime
    subject: str = field(repr=False)
    text: str = field(repr=False)
    from_spam: bool = False
    has_list_unsubscribe: bool = False
    id: str = ""
    partial: bool = False


@dataclass
class AddressedMail:
    messages: list[AddressedMessage] = field(default_factory=list)
    sender_check_failed: int = 0
    incomplete: bool = False
    # The provider, not the mail, cut the search short, so a later search can succeed.
    outage: bool = False
    _retained_bytes: int = field(default=0, init=False, repr=False)

    @contextmanager
    def capture_failure(self) -> Iterator[None]:
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - provider and decoder exceptions can contain mail or request URLs.
            self.incomplete = True
            if isinstance(exc, TimeoutError) or (
                isinstance(exc, ProviderAPIError)
                and (exc.status in RETRYABLE_STATUSES or is_rate_limit_reason(exc.code or ""))
            ):
                self.outage = True

    @property
    def over_budget(self) -> bool:
        return self._retained_bytes > EMAIL_MAX_RETAINED_BODY_BYTES

    def add(self, message: AddressedMessage) -> None:
        self._retained_bytes += len(message.subject.encode()) + len(message.text.encode())
        if self.over_budget:
            self.incomplete = True
            return
        self.messages.append(message)


# Stream large newsletters without building a tree or recursing through sender-controlled markup.
_MAX_HTML_TAGS = 50_000
_MAX_HTML_DEPTH = 160
_TABLE_SECTIONS = ("thead", "tbody", "tfoot")
_PARAGRAPH_BREAKS = frozenset(_LINE_BREAK_HTML_TAGS) | {
    "address",
    "article",
    "aside",
    "details",
    "dl",
    "dt",
    "dd",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "header",
    "hgroup",
    "hr",
    "main",
    "menu",
    "nav",
    "search",
    "section",
}
_IMPLIED_ENDS = {
    "body": (("head",), ("html", "body")),
    "li": (("li",), ("ul", "ol", "menu")),
    "p": (("p",), ("table", "td", "th", "button", "blockquote")),
    "tr": (("tr",), ("table", *_TABLE_SECTIONS)),
    "td": (("td", "th"), ("tr", "table")),
    "th": (("td", "th"), ("tr", "table")),
    "dt": (("dt", "dd"), ("dl",)),
    "dd": (("dt", "dd"), ("dl",)),
    "option": (("option",), ("select", "datalist", "optgroup")),
    **{tag: (_TABLE_SECTIONS, ("table",)) for tag in _TABLE_SECTIONS},
}


class _AddressedHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.chunks: list[str] = []
        self.removed_quote_text = False
        self._tags = 0
        self._stack: list[str] = []
        self._hidden_at = 0
        self._history = False
        self._href = ""
        self._link_start = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._tags += 1
        if tag != "p" and tag in _PARAGRAPH_BREAKS and "p" in self._stack[self._hidden_at :]:
            self._close_implied("p")
        if tag in _IMPLIED_ENDS:
            self._close_implied(tag)
        if self._tags > _MAX_HTML_TAGS or len(self._stack) >= _MAX_HTML_DEPTH:
            raise ValueError("HTML exceeds limits")
        empty = tag in (HTMLTreeBuilder.DEFAULT_EMPTY_ELEMENT_TAGS or ())
        if not empty:
            self._stack.append(tag)
        if self._hidden_at or self._history:
            return
        markers = {
            marker.casefold().removeprefix("x_")
            for key, value in attrs
            if key in {"id", "class"} and value
            for marker in value.split()
        }
        if "divrplyfwdmsg" in markers:
            self._history = True
        elif not empty and (
            tag == "blockquote"
            or tag in _NON_TEXT_HTML_TAGS
            or markers & {"gmail_quote", "yahoo_quoted", "moz-cite-prefix"}
            or any(marker.startswith("yahoo_quoted_") for marker in markers)
        ):
            self._hidden_at = len(self._stack)
        elif tag == "br" or tag in _LINE_BREAK_HTML_TAGS:
            self.chunks.append("\n")
        elif tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._link_start = len(self.chunks)

    def _close_implied(self, tag: str) -> None:
        siblings, parents = _IMPLIED_ENDS[tag]
        # An implied end inside a quote must not pop a visible ancestor outside it.
        for depth in range(len(self._stack), 0, -1):
            ancestor = self._stack[depth - 1]
            if depth < self._hidden_at or ancestor in parents:
                break
            if ancestor in siblings:
                self.handle_endtag(ancestor)
                break

    def handle_endtag(self, tag: str) -> None:
        if tag not in self._stack:
            return
        while self._stack:
            closed = self._stack.pop()
            if self._hidden_at:
                if len(self._stack) < self._hidden_at:
                    self._hidden_at = 0
            elif not self._history:
                if closed in _LINE_BREAK_HTML_TAGS:
                    self.chunks.append("\n")
                elif closed in ("td", "th", "dt", "dd", "option"):
                    self.chunks.append(" ")
                elif closed == "a" and self._href.startswith(("http://", "https://")):
                    if "".join(self.chunks[self._link_start :]).strip() != self._href:
                        self.chunks.append(f" ({self._href})")
                    self._href = ""
            if closed == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._hidden_at or self._history:
            if data.strip() and not any(tag in _NON_TEXT_HTML_TAGS for tag in self._stack):
                self.removed_quote_text = True
        else:
            self.chunks.append(data)


def addressed_body_text(decoded: str, mime_type: str) -> str:
    if mime_type != "text/html":
        return decoded
    parser = _AddressedHTML()
    parser.feed(escape_ampersands(decoded))
    parser.close()
    lines = [_INLINE_WHITESPACE.sub(" ", line).strip() for line in "".join(parser.chunks).splitlines()]
    text = _EXCESS_BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
    if not text and parser.removed_quote_text:
        raise ValueError("No current message text")
    return text


@asynccontextmanager
async def mail_client(
    client: httpx.AsyncClient | None, timeout_seconds: float | None = ADDRESSED_SEARCH_TIMEOUT_SECONDS
) -> AsyncIterator[httpx.AsyncClient]:
    with private_logging_scope(), ExitStack() as stack:
        if instrumentation is not None:
            stack.enter_context(instrumentation.suppress_instrumentation())
            stack.enter_context(instrumentation.suppress_http_instrumentation())
        async with (
            asyncio.timeout(timeout_seconds),
            nullcontext(client) if client is not None else httpx.AsyncClient(timeout=20.0) as http_client,
        ):
            yield http_client
