from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from skyvern.webeye import frame_documents
from skyvern.webeye.frame_documents import (
    FrameDocumentNotSaved,
    FrameDocumentRecorder,
    looks_like_pdf,
    save_unshown_document,
)
from skyvern.webeye.utils.page import HttpUrlResponse, SkyvernFrame
from tests.unit._frame_document_fakes import FrameDocumentRequest, PageEvents

PDF = b"%PDF-1.7 statement"


@pytest.mark.asyncio
async def test_read_back_spends_one_budget_on_every_frame(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(frame_documents, "FRAME_DOCUMENT_READ_TIMEOUT_SECONDS", 0.2)
    started: list[str] = []
    answering = False

    async def blob_read(
        *,
        page: MagicMock,
        blob_url: str,
        workflow_run_id: str | None,
        max_size_bytes: int,
        probe: bool,
        raise_too_large: bool,
    ) -> tuple[bytes, str] | None:
        started.append(blob_url)
        if not answering:
            await asyncio.Event().wait()
        return PDF, "application/octet-stream"

    monkeypatch.setattr(SkyvernFrame, "read_blob_url_bytes_and_content_type", blob_read)
    recorder = FrameDocumentRecorder()
    events = PageEvents()
    page = MagicMock(on=events.on, context=None)
    recorder.attach_page(page)
    marker = recorder.mark()
    frames = [MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/") for _ in range(3)]
    for index, frame in enumerate(frames):
        request = FrameDocumentRequest(f"blob:https://app.example.test/{index}", frame)
        events.fire("request", request)
        events.fire("requestfailed", request)

    await asyncio.wait_for(recorder.read_back(frames), timeout=5)

    assert started == ["blob:https://app.example.test/0"]
    assert [recorder.frame_document(frame).media for frame in frames] == ["", "", ""]

    # A read that was cut off counts as tried, so a slow document does not spend every later budget again.
    answering = True
    await asyncio.wait_for(recorder.read_back(frames[:1]), timeout=5)
    assert started == ["blob:https://app.example.test/0"]
    assert recorder.frame_document(frames[0]).media == ""

    # Each held body can be up to the download limit, so only the latest read is kept.
    await asyncio.wait_for(recorder.read_back(frames[1:]), timeout=5)
    assert recorder.frame_document(frames[2]).media == "application/octet-stream"
    assert recorder.kept_read(frames[1]) is None and recorder.kept_read(frames[2]) is not None
    reads = len(started)

    # The saver uses the held bytes, and names bytes accepted as a PDF as one whatever their served type.
    for frame in frames[:2]:
        events.fire("request", FrameDocumentRequest("https://app.example.test/next", frame))
    saved = await save_unshown_document(recorder, marker, page, tmp_path, accept_bytes=looks_like_pdf)

    assert saved is not None and saved.path.read_bytes() == PDF and saved.path.suffix == ".pdf"
    assert len(started) == reads

    # A document already loading when the next click starts belongs to the earlier action, not that click.
    in_flight = MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/")
    leftover = FrameDocumentRequest("https://app.example.test/earlier.pdf", in_flight)
    events.fire("request", leftover)
    click = recorder.mark()
    headers = {"content-type": "application/pdf", "content-length": "891"}
    events.fire(
        "response",
        SimpleNamespace(request=leftover, status=200, ok=True, frame=in_flight, url=leftover.url, headers=headers),
    )
    events.fire("requestfailed", leftover)
    assert recorder.unshown_since(click, page) == []

    # A download arriving while the document is read again is the file, so the read bytes are not saved as well.
    async def http_read(page: MagicMock, url: str, **_: object) -> HttpUrlResponse:
        events.fire("download", SimpleNamespace(url="blob:https://app.example.test/native"))
        return HttpUrlResponse(PDF, "application/pdf", "")

    monkeypatch.setattr(SkyvernFrame, "read_http_url_response", http_read)
    late = MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/")
    click = recorder.mark()
    late_request = FrameDocumentRequest("https://app.example.test/late.pdf", late)
    events.fire("request", late_request)
    events.fire(
        "response",
        SimpleNamespace(request=late_request, status=200, ok=True, frame=late, url=late_request.url, headers=headers),
    )
    events.fire("requestfailed", late_request)
    before = set(tmp_path.iterdir())
    assert await save_unshown_document(recorder, click, page, tmp_path, accept_bytes=looks_like_pdf) is None
    assert set(tmp_path.iterdir()) == before

    # A second document arriving while the first is read again makes the choice ambiguous, so neither is saved.
    other = MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/")

    async def http_read_while_another_lands(page: MagicMock, url: str, **_: object) -> HttpUrlResponse:
        second = FrameDocumentRequest("https://app.example.test/second.pdf", other)
        events.fire("request", second)
        events.fire(
            "response",
            SimpleNamespace(request=second, status=200, ok=True, frame=other, url=second.url, headers=headers),
        )
        events.fire("requestfailed", second)
        return HttpUrlResponse(PDF, "application/pdf", "")

    monkeypatch.setattr(SkyvernFrame, "read_http_url_response", http_read_while_another_lands)
    first = MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/")
    click = recorder.mark()
    first_request = FrameDocumentRequest("https://app.example.test/first.pdf", first)
    events.fire("request", first_request)
    events.fire(
        "response",
        SimpleNamespace(
            request=first_request, status=200, ok=True, frame=first, url=first_request.url, headers=headers
        ),
    )
    events.fire("requestfailed", first_request)
    with pytest.raises(FrameDocumentNotSaved, match="2 frames received one"):
        await save_unshown_document(recorder, click, page, tmp_path, accept_bytes=looks_like_pdf)
    assert set(tmp_path.iterdir()) == before

    # The same frame loading another document during the read leaves one candidate, but not the one that was read.
    moving = MagicMock(parent_frame=MagicMock(), url="chrome-error://chromewebdata/")

    async def http_read_while_the_frame_moves_on(page: MagicMock, url: str, **_: object) -> HttpUrlResponse:
        replacement = FrameDocumentRequest("https://app.example.test/replacement.pdf", moving)
        events.fire("request", replacement)
        events.fire(
            "response",
            SimpleNamespace(
                request=replacement, status=200, ok=True, frame=moving, url=replacement.url, headers=headers
            ),
        )
        events.fire("requestfailed", replacement)
        return HttpUrlResponse(PDF, "application/pdf", "")

    monkeypatch.setattr(SkyvernFrame, "read_http_url_response", http_read_while_the_frame_moves_on)
    click = recorder.mark()
    superseded = FrameDocumentRequest("https://app.example.test/superseded.pdf", moving)
    events.fire("request", superseded)
    events.fire(
        "response",
        SimpleNamespace(request=superseded, status=200, ok=True, frame=moving, url=superseded.url, headers=headers),
    )
    events.fire("requestfailed", superseded)
    with pytest.raises(FrameDocumentNotSaved, match="loaded another document"):
        await save_unshown_document(recorder, click, page, tmp_path, accept_bytes=looks_like_pdf)
    assert set(tmp_path.iterdir()) == before
