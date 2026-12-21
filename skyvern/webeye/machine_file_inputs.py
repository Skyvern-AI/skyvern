"""Files for a file input on a desktop machine's browser.

The machine's browser can't read the worker's disk and the relay refuses DOM.setFileInputFiles, so Playwright sets the
bytes as payloads with an in-page script.
"""

from __future__ import annotations

import asyncio
import mimetypes
from collections.abc import Sequence
from pathlib import Path

from playwright.async_api import BrowserContext, FilePayload, Page

MACHINE_BROWSER_ATTR = "_skyvern_machine_browser"
_COMMAND_LIMIT_ATTR = "_skyvern_machine_command_limit"
_COMMAND_OVERHEAD_BYTES = 64 * 1024
# Playwright refuses in-memory file payloads above this total.
_MAX_PAYLOAD_BYTES = 50 * 1024 * 1024


class MachineUploadTooLarge(ValueError):
    pass


def mark_machine_browser(context: BrowserContext, *, command_limit_bytes: int | None = None) -> None:
    """``command_limit_bytes`` is for a browser dialed straight at the bridge, where an oversized command closes the
    socket instead of getting a CDP error back, so the upload is refused here before it is sent."""
    setattr(context, MACHINE_BROWSER_ATTR, True)
    setattr(context, _COMMAND_LIMIT_ATTR, command_limit_bytes)


def is_machine_browser(page: Page) -> bool:
    try:
        context = page.context
    except AttributeError:
        return False
    return getattr(context, MACHINE_BROWSER_ATTR, False) is True


def _payload(path: str) -> FilePayload:
    file = Path(path)
    mime_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    return FilePayload(name=file.name, mimeType=mime_type, buffer=file.read_bytes())


async def input_files_for(page: Page, files: str | Sequence[str]) -> str | list[str | Path | FilePayload]:
    if isinstance(files, str) and not files:
        return files
    paths: list[str] = [files] if isinstance(files, str) else list(files)
    if not is_machine_browser(page):
        unchanged: list[str | Path | FilePayload] = list(paths)
        return files if isinstance(files, str) else unchanged
    sizes = [Path(path).stat().st_size for path in paths]
    if sum(sizes) > _MAX_PAYLOAD_BYTES:
        raise MachineUploadTooLarge(
            f"These files total {sum(sizes)} bytes, over the {_MAX_PAYLOAD_BYTES} byte limit for files "
            "sent to a desktop machine's browser, so they were not attached."
        )
    limit = getattr(page.context, _COMMAND_LIMIT_ATTR, None)
    if isinstance(limit, int):
        # Payloads travel base64-encoded inside one CDP command, beside the names, types and page function.
        encoded = sum(4 * ((size + 2) // 3) for size in sizes)
        if encoded > limit - _COMMAND_OVERHEAD_BYTES:
            raise MachineUploadTooLarge(
                f"These files are {encoded} bytes once base64-encoded, over the desktop relay's {limit} byte limit "
                "for one command, so they were not attached. File contents travel at about 4/3 of the file size."
            )
    return [await asyncio.to_thread(_payload, path) for path in paths]
