"""Documents a child frame received that the browser neither showed nor saved, and the one writer that saves them."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import os
import re
import uuid
import weakref
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import NamedTuple

import structlog
from playwright.async_api import BrowserContext, Download, Frame, Page, Request, Response

from skyvern.forge.sdk.api.files import resolve_run_download_id
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.webeye.cdp_download_interceptor import (
    MAX_FILE_SIZE_BYTES,
    download_filename_from_suffix,
    extract_filename,
    normalize_download_filename,
    publish_download_bytes_for_context,
)
from skyvern.webeye.utils.page import BlobTooLargeError, SkyvernFrame

LOG = structlog.get_logger()

FRAME_DOCUMENT_READ_TIMEOUT_SECONDS = 30.0
_KEPT = 32


class FrameDocument(NamedTuple):
    url: str
    media: str
    size: int | None
    # False when no response was seen: the type and size then come only from reading the document again.
    answered: bool


def saves_as_document(media: str) -> bool:
    return media != "text/html"


# The type is page-controlled and reaches the model's text, so only RFC 7230 token characters and "/" are kept.
_NOT_MEDIA_TYPE = re.compile(r"[^!#$%&'*+.^_`|~0-9a-z/-]")


def _media_type(content_type: str) -> str:
    return _NOT_MEDIA_TYPE.sub("", content_type.split(";", 1)[0].strip().lower())[:80]


def looks_like_pdf(data: bytes) -> bool:
    # %PDF- at the very start, after at most one exact UTF-8 BOM, so an error page that mentions the marker is refused.
    header = data[3:] if data[:3] == b"\xef\xbb\xbf" else data
    return header[:5] == b"%PDF-"


@dataclasses.dataclass
class _FrameLoad:
    """A child frame's latest navigation while it loads: its request, the 2xx document that answered it, and whether the
    browser saved the load as a download."""

    request: Request
    # When the load was first seen, so one already in flight at a marker never counts as after it.
    seq: int
    document: FrameDocument | None = None
    saved: bool = False


@dataclasses.dataclass
class _Recorded:
    document: FrameDocument
    page: Page
    seq: int
    read_back: bool = False
    read: _Read | None = None


_Read = tuple[bytes, str, str]


class _Download(NamedTuple):
    seq: int
    page: Page
    download: Download


@dataclasses.dataclass(frozen=True)
class UnshownDocument:
    frame: Frame
    page: Page
    document: FrameDocument
    read: _Read | None = None


@dataclasses.dataclass(frozen=True)
class SavedFrameDocument:
    path: Path
    sha256: str
    media: str


class FrameDocumentNotSaved(Exception):
    pass


class FrameDocumentRecorder:
    """Per browser context, on every tab: each child frame's document whose load the browser gave up without saving it
    as a download, which is how a document it will not display ends (http(s) needs a 2xx answer, blob: may not)."""

    def __init__(self) -> None:
        self._seq = 0
        self._loads: dict[Frame, _FrameLoad] = {}
        self._documents: dict[Frame, _Recorded] = {}
        self._downloads: list[_Download] = []
        self._pages: weakref.WeakSet[Page] = weakref.WeakSet()
        self._opened_at: weakref.WeakKeyDictionary[Page, int] = weakref.WeakKeyDictionary()
        self._openers: weakref.WeakKeyDictionary[Page, Page] = weakref.WeakKeyDictionary()
        self._changed = asyncio.Event()

    def mark(self) -> int:
        self._seq += 1
        return self._seq

    def attach_page(self, page: Page) -> None:
        if page in self._pages:
            return
        self._pages.add(page)
        self._opened_at[page] = self.mark()
        hooks: dict[str, Callable[..., object]] = {
            "request": self._on_request,
            "response": self._on_response,
            "requestfinished": self._ended,
            "requestfailed": partial(self._on_failed, page),
            "download": partial(self._on_download, page),
            "popup": partial(self._on_popup, page),
        }
        for event, hook in hooks.items():
            with contextlib.suppress(Exception):
                page.on(event, hook)

    def _on_popup(self, opener: Page, popup: Page) -> None:
        self._openers[popup] = opener
        self.attach_page(popup)

    def _on_request(self, request: Request) -> None:
        with contextlib.suppress(Exception):
            if request.resource_type == "document" and request.url.startswith(("http", "blob:")):
                self._documents.pop(request.frame, None)
                if request.frame.parent_frame:
                    self._loads.pop(request.frame, None)
                    self._loads[request.frame] = _FrameLoad(request, self.mark())
                    # A load that never reports its end must not be kept for the life of the context.
                    while len(self._loads) > _KEPT:
                        self._loads.pop(next(iter(self._loads)))

    def _on_response(self, response: Response) -> None:
        with contextlib.suppress(Exception):
            request = response.request
            # 204 and 205 are 2xx answers that carry no document.
            carries_document = response.ok and response.status not in (204, 205)
            if request.resource_type == "document" and carries_document and response.frame.parent_frame:
                # A load that began before the recorder attached is first seen here.
                load = self._loads.get(response.frame)
                if load is None:
                    load = self._loads[response.frame] = _FrameLoad(request, self.mark())
                if load.request is request:
                    headers = response.headers
                    length = headers.get("content-length", "")
                    media = _media_type(headers.get("content-type", ""))
                    load.document = FrameDocument(
                        response.url, media, int(length) if length.isdigit() else None, answered=True
                    )

    def _ended(self, request: Request) -> tuple[Frame, _FrameLoad] | None:
        with contextlib.suppress(Exception):
            if request.resource_type == "document":
                load = self._loads.get(request.frame)
                if load is not None and load.request is request:
                    return request.frame, self._loads.pop(request.frame)
        return None

    def _on_failed(self, page: Page, request: Request) -> None:
        ended = self._ended(request)
        if ended is None:
            return
        frame, load = ended
        if load.document is None and load.request.url.startswith("blob:"):
            # Patchright reports a blob: document request only when its load ends, and never reports its response.
            load.document = FrameDocument(load.request.url, "", None, answered=False)
        # A blob: address names one object, so a download of it earlier is this load, reported late.
        downloaded = load.request.url.startswith("blob:") and any(
            entry.download.url == load.request.url for entry in self._downloads
        )
        if load.document is None or load.saved or downloaded:
            return
        self._documents.pop(frame, None)
        self._documents[frame] = _Recorded(load.document, page, load.seq)
        while len(self._documents) > _KEPT:
            self._documents.pop(next(iter(self._documents)))
        self._changed.set()

    def _on_download(self, page: Page, download: Download) -> None:
        with contextlib.suppress(Exception):
            # The load a download came from is given up like a document left unshown, before or after this event.
            for load in self._loads.values():
                if load.request.url == download.url:
                    load.saved = True
            for frame in [f for f, recorded in self._documents.items() if recorded.document.url == download.url]:
                del self._documents[frame]
        self._downloads.append(_Download(self.mark(), page, download))
        del self._downloads[:-_KEPT]
        self._changed.set()

    def frame_document(self, frame: Frame) -> FrameDocument | None:
        """The document `frame`'s latest navigation received and the browser neither displayed nor saved."""
        recorded = self._documents.get(frame)
        if recorded is None:
            return None
        document = recorded.document
        # A body cut off part-way also ends in a failed load, and the frame then shows what arrived at the document's
        # own address.
        showing = str(frame.url).split("#", 1)[0] == document.url.split("#", 1)[0]
        return None if showing else document

    async def read_back(self, frames: Iterable[Frame], deadline: float | None = None) -> None:
        """Gives each of `frames`' documents that no response described the type and size reading it again returns,
        once per record and within one total budget ending no later than the loop-time `deadline`; one that cannot be
        read, or whose read was cut off, keeps no type."""
        context = skyvern_context.current()
        workflow_run_id = context.workflow_run_id if context is not None else None
        ends = asyncio.get_running_loop().time() + FRAME_DOCUMENT_READ_TIMEOUT_SECONDS
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(ends if deadline is None else min(ends, deadline)):
                for frame in list(frames):
                    recorded = self._documents.get(frame)
                    if recorded is None or recorded.document.answered or recorded.read_back:
                        continue
                    recorded.read_back = True
                    try:
                        read = await _read_again(
                            recorded.page, recorded.document.url, workflow_run_id, self.opener(recorded.page)
                        )
                    except Exception:
                        read = None
                    if read is not None:
                        # Each body can be up to MAX_FILE_SIZE_BYTES, so a context holds only the latest one.
                        for other in self._documents.values():
                            other.read = None
                        recorded.read = read
                        media = _media_type(read[1])
                        recorded.document = recorded.document._replace(media=media, size=len(read[0]))

    def _scope(self, marker: int, page: Page) -> list[Page]:
        """`page` and the tabs it, or a tab in scope, opened after `marker`."""
        scope = [page]
        grew = True
        while grew:
            grew = False
            for other in list(self._pages):
                if other not in scope and self._opened_at.get(other, 0) > marker and self._openers.get(other) in scope:
                    scope.append(other)
                    grew = True
        return scope

    def unshown_since(self, marker: int, page: Page) -> list[UnshownDocument]:
        """Each document, other than a web page, that a frame of `page` or of a tab it opened received after `marker`
        and did not show."""
        scope = self._scope(marker, page)
        return [
            UnshownDocument(frame, recorded.page, recorded.document, recorded.read)
            for frame, recorded in list(self._documents.items())
            if recorded.seq > marker
            and recorded.page in scope
            and saves_as_document(recorded.document.media)
            and self.frame_document(frame) is not None
        ]

    async def read_unshown_since(self, marker: int, page: Page, deadline: float | None = None) -> list[UnshownDocument]:
        """`unshown_since` once the documents no response described are read back, which drops any web page."""
        await self.read_back((document.frame for document in self.unshown_since(marker, page)), deadline)
        return self.unshown_since(marker, page)

    def downloads_since(self, marker: int, page: Page) -> list[Download]:
        scope = self._scope(marker, page)
        return [entry.download for entry in self._downloads if entry.seq > marker and entry.page in scope]

    async def wait_for_unshown(self, marker: int, page: Page) -> None:
        """Returns once a document or a download reaches `page` or a tab it opened after `marker`."""
        await self._wait_until(lambda: bool(self.unshown_since(marker, page) or self.downloads_since(marker, page)))

    async def wait_for_download(self, marker: int, page: Page) -> Download:
        """The first download that reached `page` or a tab it opened after `marker`, once one has."""
        await self._wait_until(lambda: bool(self.downloads_since(marker, page)))
        return self.downloads_since(marker, page)[0]

    async def _wait_until(self, reached: Callable[[], bool]) -> None:
        while True:
            self._changed.clear()
            if reached():
                return
            await self._changed.wait()

    def opener(self, page: Page) -> Page | None:
        return self._openers.get(page)

    def kept_read(self, frame: Frame) -> _Read | None:
        recorded = self._documents.get(frame)
        return recorded.read if recorded is not None else None

    def forget(self, frame: Frame) -> None:
        self._documents.pop(frame, None)

    def clear(self) -> None:
        self._loads.clear()
        self._documents.clear()
        self._downloads.clear()


_RECORDERS: weakref.WeakKeyDictionary[BrowserContext, FrameDocumentRecorder] = weakref.WeakKeyDictionary()


def drop_frame_document_recorder(context: BrowserContext) -> None:
    # Records hold the context's pages, which hold the context, so the weak key alone never lets it go.
    recorder = _RECORDERS.pop(context, None)
    if recorder is not None:
        recorder.clear()


def ensure_frame_document_recorder(context: BrowserContext) -> FrameDocumentRecorder:
    """The context's recorder, attached once; each call also attaches pages the context opened before it."""
    recorder = _RECORDERS.get(context)
    if recorder is None:
        recorder = FrameDocumentRecorder()
        _RECORDERS[context] = recorder
        with contextlib.suppress(Exception):
            context.on("page", recorder.attach_page)
            context.on("close", drop_frame_document_recorder)
    try:
        for page in list(context.pages):
            recorder.attach_page(page)
    except Exception:
        LOG.debug("frame document recorder could not list the context's pages", exc_info=True)
    return recorder


async def record_configured_target(path: Path) -> None:
    # Completion, not intent: only bytes Skyvern finished writing to a target it named count.
    context = skyvern_context.current()
    if context is not None and path.name in context.download_suffix_applied_files:
        run_id = resolve_run_download_id(context, fallback_run_id=context.workflow_run_id)
        if run_id is not None:
            await context.record_configured_download(str(path), run_id)


def download_target_path(download_dir: Path, suggested_filename: str | None) -> Path:
    filename = Path(suggested_filename or "download").name
    stem, suffix = os.path.splitext(filename)
    context = skyvern_context.current()
    download_suffix = context.download_suffix if context else None
    if download_suffix:
        # Name the file by the block-configured download_suffix so the watcher syncs the
        # request-based name instead of the site's suggested name.
        existing = {p.name for p in download_dir.iterdir()} if download_dir.exists() else set()
        target_name = download_filename_from_suffix(download_suffix, suffix, existing, original_filename=filename)
        if context:
            context.download_suffix_applied_files[target_name] = (filename, download_suffix)
        LOG.info(
            "download_suffix_target_named",
            context_task_id=context.task_id if context else None,
            context_download_suffix_fp=diagnostic_fingerprint(download_suffix),
            suggested_filename_fp=diagnostic_fingerprint(suggested_filename),
            desired_name_fp=diagnostic_fingerprint(target_name),
        )
        return download_dir / target_name
    return download_dir / f"{uuid.uuid4()}-{stem or 'download'}{suffix}"


async def _read(page: Page, url: str, workflow_run_id: str | None) -> tuple[bytes, str, str] | None:
    if url.startswith("blob:"):
        blob = await SkyvernFrame.read_blob_url_bytes_and_content_type(
            page=page,
            blob_url=url,
            workflow_run_id=workflow_run_id,
            max_size_bytes=MAX_FILE_SIZE_BYTES,
            probe=True,
            raise_too_large=True,
        )
        return (blob[0], blob[1], "") if blob is not None else None
    response = await SkyvernFrame.read_http_url_response(
        page,
        url,
        workflow_run_id=workflow_run_id,
        max_size_bytes=MAX_FILE_SIZE_BYTES,
        timeout_ms=FRAME_DOCUMENT_READ_TIMEOUT_SECONDS * 1000,
    )
    return (response.body, response.content_type, response.content_disposition) if response is not None else None


async def _read_again(
    page: Page, url: str, workflow_run_id: str | None, opener: Page | None
) -> tuple[bytes, str, str] | None:
    async with asyncio.timeout(FRAME_DOCUMENT_READ_TIMEOUT_SECONDS):
        read = await _read(page, url, workflow_run_id)
        # A tab opened blank by script shows no origin of its own to read from; its opener minted the address.
        if read is None and opener is not None:
            read = await _read(opener, url, workflow_run_id)
    return read


async def _read_document(page: Page, url: str, opener: Page | None) -> _Read:
    context = skyvern_context.current()
    workflow_run_id = context.workflow_run_id if context is not None else None
    try:
        read = await _read_again(page, url, workflow_run_id, opener)
    except TimeoutError:
        raise FrameDocumentNotSaved(
            f"reading it again did not finish within {FRAME_DOCUMENT_READ_TIMEOUT_SECONDS:g} s"
        ) from None
    except BlobTooLargeError:
        raise FrameDocumentNotSaved(f"it is larger than the {MAX_FILE_SIZE_BYTES} byte download limit") from None
    if read is None:
        raise FrameDocumentNotSaved("it could not be read again from this page or the page that opened it")
    return read


async def save_frame_document(
    page: Page,
    url: str,
    downloads_dir: str | Path,
    expected_type: str | None,
    *,
    accept_bytes: Callable[[bytes], bool] | None = None,
    read: _Read | None = None,
    opener: Page | None = None,
) -> SavedFrameDocument:
    """Reads `url` again from `page`, then from `opener`, unless `read` already holds that read, and saves it as a
    download, or raises FrameDocumentNotSaved saying why not. A re-read is not the response the frame got, so a
    document loaded by a POST, or served once, can differ."""
    if read is None:
        read = await _read_document(page, url, opener)
    body, content_type, disposition = read
    media = _media_type(content_type)
    accepted = accept_bytes is not None and accept_bytes(body)
    # Bytes the caller accepted as a PDF are saved as one whatever type they were served with.
    pdf = accepted and looks_like_pdf(body)
    if not media and not pdf:
        raise FrameDocumentNotSaved("reading it again returned no type")
    if not saves_as_document(media):
        raise FrameDocumentNotSaved("reading it again returned a web page, not a document")
    if expected_type and media != expected_type:
        raise FrameDocumentNotSaved(f"reading it again returned {media}, not the {expected_type} it received")
    if (media == "application/pdf" and not looks_like_pdf(body)) or (accept_bytes is not None and not accepted):
        raise FrameDocumentNotSaved(f"its bytes are not the {media or 'document'} it was served as")
    if pdf:
        media = "application/pdf"
    named = extract_filename({"content-disposition": disposition}, "" if url.startswith("blob:") else url)
    name = normalize_download_filename(named or "download", media) or "download"
    if pdf and Path(name).suffix.lower() != ".pdf":
        name = f"{Path(name).stem or 'download'}.pdf"
    sha256 = hashlib.sha256(body).hexdigest()
    handled, published = publish_download_bytes_for_context(page.context, body, name, media)
    if handled:
        if published is None:
            raise FrameDocumentNotSaved("the browser's download store did not accept it")
        return SavedFrameDocument(published, sha256, media)
    target = download_target_path(Path(downloads_dir), name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        await record_configured_target(target)
    except OSError:
        LOG.warning("frame document save failed", exc_info=True)
        raise FrameDocumentNotSaved("it could not be written to the run's downloads") from None
    return SavedFrameDocument(target, sha256, media)


def _unsaved_document_reason(documents: list[UnshownDocument], why: str) -> str:
    media = ", ".join(dict.fromkeys(document.document.media or "no type" for document in documents))[:120]
    # With no response seen, whether the browser showed a blob: document is unknown.
    if documents and all(document.document.answered for document in documents):
        return f"a frame received {media} the browser did not show, and it was not saved: {why}"
    return f"a framed blob document ({media or 'no type'}) was not saved: {why}"


def _ambiguous(documents: list[UnshownDocument]) -> str:
    why = f"{len(documents)} frames received one, so which one was asked for is unknown"
    return _unsaved_document_reason(documents, why)


async def save_unshown_document(
    recorder: FrameDocumentRecorder,
    marker: int,
    page: Page,
    downloads_dir: str | Path,
    *,
    accept_bytes: Callable[[bytes], bool] | None = None,
) -> SavedFrameDocument | None:
    """Saves the one document a frame of `page`, or of a tab it opened, got since `marker` and did not show, unless a
    download reached them; None when there is none, and FrameDocumentNotSaved with the reason when it is not saved."""
    try:
        async with asyncio.timeout(FRAME_DOCUMENT_READ_TIMEOUT_SECONDS):
            unshown = await recorder.read_unshown_since(marker, page)
            if not unshown or recorder.downloads_since(marker, page):
                return None
            if len(unshown) > 1:
                raise FrameDocumentNotSaved(_ambiguous(unshown))
            document = unshown[0]
            try:
                read = document.read or await _read_document(
                    document.page, document.document.url, recorder.opener(document.page)
                )
                # A download that arrived during the read is the file; saving these bytes too would be a second one.
                if recorder.downloads_since(marker, page):
                    return None
                if len(current := await recorder.read_unshown_since(marker, page)) > 1:
                    raise FrameDocumentNotSaved(_ambiguous(current))
                if [(c.frame, c.document.url) for c in current] != [(document.frame, document.document.url)]:
                    raise FrameDocumentNotSaved("the frame loaded another document while it was read again")
                saved = await save_frame_document(
                    document.page,
                    document.document.url,
                    downloads_dir,
                    document.document.media,
                    accept_bytes=accept_bytes,
                    read=read,
                )
            except FrameDocumentNotSaved as exc:
                raise FrameDocumentNotSaved(_unsaved_document_reason(unshown, str(exc))) from None
    except TimeoutError:
        why = f"reading it again did not finish within {FRAME_DOCUMENT_READ_TIMEOUT_SECONDS:g} s"
        raise FrameDocumentNotSaved(_unsaved_document_reason(recorder.unshown_since(marker, page), why)) from None
    recorder.forget(document.frame)
    return saved
