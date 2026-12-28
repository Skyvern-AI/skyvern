"""The browser events of a child frame's document load, fired at the handlers a FrameDocumentRecorder put on a page."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock


class PageEvents:
    """Keeps the handlers a page's `.on` registers, so a test fires browser events at them."""

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[..., object]]] = {}

    def on(self, event: str, handler: Callable[..., object]) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def fire(self, event: str, *args: object) -> None:
        for handler in list(self._handlers.get(event, ())):
            handler(*args)


class FrameDocumentRequest:
    resource_type = "document"
    method = "GET"
    redirected_from = None

    def __init__(self, url: str, frame: MagicMock) -> None:
        self.url = url
        self.frame = frame


def answer_document(
    events: PageEvents, request: FrameDocumentRequest, media: str = "application/pdf", length: str = "891"
) -> FrameDocumentRequest:
    events.fire("request", request)
    headers = {"content-type": media, "content-length": length}
    events.fire(
        "response",
        SimpleNamespace(request=request, status=200, ok=True, frame=request.frame, url=request.url, headers=headers),
    )
    return request


def leave_document_unshown(events: PageEvents, frame: MagicMock, url: str, media: str = "application/pdf") -> None:
    events.fire("requestfailed", answer_document(events, FrameDocumentRequest(url, frame), media))
