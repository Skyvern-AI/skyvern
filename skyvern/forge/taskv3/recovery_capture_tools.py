"""Page-capture publication for the Code block AI fallback: the model names the file at most, the bytes are a
screenshot of the live page, and the run, organization and allowed formats come from the publisher."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog
from playwright.async_api import Frame, Page

from skyvern.config import settings
from skyvern.forge.taskv3.loop import ToolResult, ToolSpec
from skyvern.webeye.utils.page import SECRET_VISUAL_MASK_ATTRIBUTE, SECRET_VISUAL_MASK_SCRIPT

if TYPE_CHECKING:
    from skyvern.forge.taskv3.tools import PageProvider

LOG = structlog.get_logger()

PUBLISH_PAGE_CAPTURE_TOOL = "publish_page_capture"
CaptureFormat = Literal["pdf", "png"]
CAPTURE_EXTENSIONS: dict[CaptureFormat, str] = {"pdf": ".pdf", "png": ".png"}
_DEFAULT_STEM = "page_capture"
_FIELD_SELECTOR = "input, textarea, [contenteditable]"
# Run in the parent on the frame's element: an iframe that has loaded nothing still shows an empty placeholder
# document of the parent's origin, readable even when the frame never answers. Empty means only an empty head and
# body with no open shadow root; a closed one is beyond query_selector_all in every frame, so it is not checked here.
_EMPTY_FRAME_SCRIPT = """(owner) => {
  let doc = null;
  try { doc = owner.contentDocument; } catch (error) {}
  if (!doc || !doc.head || !doc.body) return false;
  return doc.documentElement.childNodes.length === 2 && doc.head.childNodes.length === 0
    && doc.body.childNodes.length === 0 && doc.body.shadowRoot === null;
}"""
_FIELD_STATES_SCRIPT = f"""(fields) => fields.map((field) => [
  field.tagName === "INPUT" && String(field.getAttribute("type") || "").toLowerCase() === "password",
  field.isContentEditable ? field.innerText : String(field.value ?? ""),
  field.getAttribute("{SECRET_VISUAL_MASK_ATTRIBUTE}") === "true",
])"""


class RecoveryCaptureError(Exception):
    """A publication refusal whose message is safe to show the recovery model."""


@dataclass(frozen=True)
class RecoveryCaptureReceipt:
    filename: str
    size: int


class RecoveryCapturePublisher(Protocol):
    @property
    def formats(self) -> tuple[CaptureFormat, ...]: ...

    @property
    def full_page(self) -> bool: ...

    @property
    def published_artifact_ids(self) -> list[str]: ...

    def secret_values(self) -> Collection[str]: ...

    async def publish_capture(
        self, filename: str, png: bytes, *, capture_format: CaptureFormat
    ) -> RecoveryCaptureReceipt: ...

    def stamp(self, output: dict[str, Any] | list | str | None) -> dict[str, Any] | list | str | None: ...

    async def unpublish(self) -> None: ...

    async def aclose(self) -> None: ...


def capture_filename(requested: object, extension: str) -> str:
    stem = requested.strip() if isinstance(requested, str) and requested.strip() else _DEFAULT_STEM
    return stem if stem.lower().endswith(extension) else f"{stem}{extension}"


async def frame_has_no_content(frame: Frame) -> bool:
    """Whether the parent reads this URL-less frame's document as empty, as for an iframe that has loaded nothing."""
    if frame.url or frame.parent_frame is None:
        return False
    owner = await frame.frame_element()
    try:
        return bool(await owner.evaluate(_EMPTY_FRAME_SCRIPT))
    finally:
        await owner.dispose()


async def mask_secret_fields(page: Page, secrets: Collection[str], *, mask: bool = True) -> bool:
    """Whether every password field and every field whose value is a run secret, in every frame, was already masked;
    with ``mask``, masks the rest. Values are compared in Python, so no secret is ever sent to the page."""
    frames = [frame for frame in page.frames if not frame.is_detached()]
    return all(await asyncio.gather(*(_mask_frame_secret_fields(frame, secrets, mask) for frame in frames)))


async def _mask_frame_secret_fields(frame: Frame, secrets: Collection[str], mask: bool) -> bool:
    if await frame_has_no_content(frame):
        return True
    fields = await frame.query_selector_all(_FIELD_SELECTOR)
    all_masked = True
    try:
        states = await frame.evaluate(_FIELD_STATES_SCRIPT, fields) if fields else []
        for field, (is_password, value, masked) in zip(fields, states, strict=True):
            if (is_password or value in secrets) and not masked:
                all_masked = False
                if mask:
                    await field.evaluate(SECRET_VISUAL_MASK_SCRIPT)
    finally:
        await asyncio.gather(*(field.dispose() for field in fields), return_exceptions=True)
    return all_masked


def build_recovery_capture_tools(publisher: RecoveryCapturePublisher, page_provider: PageProvider) -> list[ToolSpec]:
    formats = publisher.formats
    if not formats:
        return []

    async def _publish(args: dict[str, Any]) -> ToolResult:
        # Each capture counts toward the run's generated-file contract, so a second could stand in for another file.
        if publisher.published_artifact_ids:
            return ToolResult.error("this recovery already published its capture; nothing was captured")
        capture_format = args.get("format") or formats[0]
        if capture_format not in formats:
            return ToolResult.error(f"format must be one of {list(formats)}; nothing was captured")
        filename = capture_filename(args.get("filename"), CAPTURE_EXTENSIONS[capture_format])
        try:
            page = await page_provider()
        except Exception:
            page = None
        if page is None:
            return ToolResult.error(
                "the browser page is unavailable; nothing was captured", error_class="page_unavailable"
            )
        timeout_seconds = settings.BROWSER_SCREENSHOT_TIMEOUT_MS / 1000
        try:
            async with asyncio.timeout(timeout_seconds):
                await mask_secret_fields(page, publisher.secret_values())
        except Exception:
            LOG.warning("taskv3 page capture could not mask secret fields", exc_info=True)
            return ToolResult.error("the page's secret fields could not be masked; nothing was captured")
        try:
            async with asyncio.timeout(timeout_seconds):
                png = await page.screenshot(
                    full_page=publisher.full_page, timeout=settings.BROWSER_SCREENSHOT_TIMEOUT_MS
                )
        except Exception as exc:
            LOG.warning("taskv3 page capture screenshot failed", exc_info=True)
            return ToolResult.error(f"the page could not be captured: {type(exc).__name__}; nothing was published")
        # A field rendered after the mask pass may be in the screenshot unmasked.
        try:
            async with asyncio.timeout(timeout_seconds):
                masked = await mask_secret_fields(page, publisher.secret_values(), mask=False)
        except Exception:
            LOG.warning("taskv3 page capture could not re-check secret fields", exc_info=True)
            return ToolResult.error(
                "the page's secret fields could not be re-checked after the capture; nothing was published"
            )
        if not masked:
            return ToolResult.error("an unmasked secret field was on the page after the capture; nothing was published")
        try:
            receipt = await publisher.publish_capture(filename, png, capture_format=capture_format)
        except RecoveryCaptureError as refusal:
            return ToolResult.error(f"the capture was not published: {refusal}")
        except Exception:
            LOG.warning("taskv3 page capture publish failed", exc_info=True)
            return ToolResult.error("the capture was not published: the file could not be registered")
        return ToolResult.ok(f"published {receipt.filename} ({receipt.size} bytes) as a file of this run")

    described = " or ".join(capture_format.upper() for capture_format in formats)
    extent = (
        "the whole scrollable current page (a panel that scrolls on its own shows only its visible part)"
        if publisher.full_page
        else "the visible part of the current page"
    )
    return [
        ToolSpec(
            name=PUBLISH_PAGE_CAPTURE_TOOL,
            description=(
                f"Take a screenshot of {extent}, with password fields and fields holding run secrets masked, and "
                f"publish it as a {described} file of this workflow run. A recovery publishes at most one capture. "
                "Returns the published file's name and size, or why it could not be published."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "File name for the capture; the format's extension is added when missing.",
                    },
                    "format": {
                        "type": "string",
                        "enum": list(formats),
                        "description": f"File format of the capture; defaults to {formats[0]}.",
                    },
                },
            },
            handler=_publish,
        )
    ]
