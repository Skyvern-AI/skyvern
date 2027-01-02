"""`read_file`: reads a file that this run downloaded."""

from __future__ import annotations

import asyncio
import codecs
import io
import os
import shutil
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from itertools import count, islice
from pathlib import Path
from typing import Any, TypeVar

import filetype
import structlog
from PIL import Image

from skyvern.config import settings
from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX, MAX_FILE_PARSE_INPUT_TOKENS, MAX_IMAGE_BLOCKS
from skyvern.file_parser.client import IsolatedFileParserError, IsolatedParserResult, parse_file_remotely
from skyvern.file_parser.parser import OLE_CFB_MAGIC, ParserLimits, parse_file_plain
from skyvern.file_parser.plain_text import decode_plain_text
from skyvern.forge import app
from skyvern.forge.sdk.api.files import (
    list_files_in_directory,
    make_run_temp_directory,
    resolve_run_download_id,
)
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.base import (
    get_download_retry_started_at,
    is_download_timestamp_current,
    scope_session_downloads,
)
from skyvern.forge.sdk.artifact.utils import verified_cell_download
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import _file_identity
from skyvern.forge.sdk.utils.capped_subprocess import (
    CappedSubprocessError,
    hit_resource_limit,
    run_in_capped_subprocess,
)
from skyvern.forge.sdk.utils.pdf_parser import credential_free_env
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.forge.taskv3.loop import ToolResult, ToolSpec, current_turn, file_picture_turns
from skyvern.forge.taskv3.opaque_refs import OpaqueUrlRefs
from skyvern.forge.taskv3.tools import (
    _DOWNLOAD_NOTICE_SANITIZE_RE,
    _model_text,
    _read_offset,
    _shown_download_name,
    _window,
)
from skyvern.webeye.native_downloads import browser_saved_name, new_downloads, suggested_download_name

LOG = structlog.get_logger()

_T = TypeVar("_T")

READ_FILE_TOOL_NAME = "read_file"
READ_FILE_TIMEOUT_SECONDS = 120.0
_MAX_MB = 64
_MAX_BYTES = _MAX_MB * 1024 * 1024
# A text is decoded and masked in the worker, outside the parser's memory limit, and masked as a whole for each part.
_MAX_TEXT_MB = 4
_MAX_TEXT_BYTES = _MAX_TEXT_MB * 1024 * 1024
_MAX_PAGES_PER_CALL = 5
# A request takes MAX_IMAGE_BLOCKS pictures. look and observe attach one each, so two stay free for them.
_TURN_PICTURES = MAX_IMAGE_BLOCKS - 2
_TURN_PICTURE_BYTES = 10_000_000
# Some models read a picture at its full size, and a clean scan compresses well: without this limit, a few calls could
# fill the context.
_TURN_PICTURE_PIXELS = 50_000_000
_MAX_LISTED_NAMES = 200
# The parser service takes a 32-bit number.
_MAX_PAGE_NUMBER = 2**31 - 1
_PDF_HEADER_WITHIN_BYTES = 1024
_TEXT_CONTROLS = "\t\n\v\f\r\x1b"

_KIND_BY_MIME = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "excel",
    "application/vnd.oasis.opendocument.spreadsheet": "excel",
    "application/zip": "zip",
}
# An Office file whose entries stand in an unusual order looks like any other ZIP.
_KIND_BY_ZIP_SUFFIX = {".docx": "docx", ".xlsx": "excel", ".xlsm": "excel", ".xlsb": "excel"}
_KIND_BY_OLE_STREAM = {
    "EncryptedPackage".encode("utf-16-le"): "locked_office",
    "WordDocument".encode("utf-16-le"): "doc",
    "Workbook".encode("utf-16-le"): "excel",
    "Book".encode("utf-16-le"): "excel",
}
_UNREADABLE_KINDS = {
    "empty": "is empty (0 B).",
    "long_text": f"can't be read: it is a text file larger than the {_MAX_TEXT_MB} MB of text that read_file opens.",
    "doc": "can't be read: it is in the old Word format (.doc), which read_file does not open.",
    "rtf": "can't be read: it is in the RTF format, which read_file does not open.",
    "locked_office": "can't be read: it is protected with a password.",
    "other": "can't be read: its content is neither text nor a PDF, Word, Excel, ZIP or picture file.",
}
_KIND_LABELS = {"pdf": "PDF", "docx": "Word file", "image": "picture file", "text": "text file"}

_DESCRIPTION = (
    "Read a file that this run downloaded, also in an earlier block. name is the file's name as its download result "
    "gives it; a name that matches no file gives the names there are. Text comes in parts; a part that is not the last "
    "ends with the offset of the next one. A PDF gives its text{pdf} A ZIP file gives the names of the files in it, "
    "and a workbook gives the rows of one sheet and the names of its other sheets. To read one of those, put its name "
    "after a slash: archive.zip/inner/list.pdf, book.xlsx/Sheet2."
)
_PDF_WITH_PICTURES = (
    f", and page shows its pages from that page on as pictures, up to {_MAX_PAGES_PER_CALL} a call. A PDF without "
    "usable text, and a picture file, come as pictures by themselves."
)
_PDF_WITHOUT_PICTURES = ". You get no pictures in this run, so a scan or a picture file can't be read."


class _CannotRead(Exception):
    """Carries the sentence that the model gets. `outcome` is for the log, which must not show a file's name."""

    def __init__(self, sentence: str, outcome: str) -> None:
        super().__init__(sentence)
        self.sentence = sentence
        self.outcome = outcome


@dataclass(frozen=True)
class _RunFile:
    name: str
    identity: tuple[str | int, ...]
    size: int | None
    # Other names that a download result or the browser gave it.
    aliases: frozenset[str] = frozenset()
    path: Path | None = None
    uri: str | None = None
    artifact: Artifact | None = None
    # The names of this run's older files that had the same name, the oldest first.
    older: tuple[str, ...] = ()

    @property
    def shown(self) -> str:
        return _shown_download_name(self.name)


@dataclass(frozen=True)
class _Page:
    pictures: list[bytes]
    pixels: int

    @property
    def size(self) -> int:
        return sum(map(len, self.pictures))


@dataclass
class _Content:
    shown_name: str
    kind: str
    facts: list[str]
    # As the file holds it. What the model may not see is hidden in each call, since a secret can be added later.
    text: str | None = None
    pages: dict[int, _Page] = field(default_factory=dict)
    total_pages: int = 0
    # The pages were asked for, so they don't say that the PDF has no usable text.
    pages_asked_for: bool = False

    def answers(self, page: int) -> bool:
        if page:
            return page in self.pages or page > self.total_pages
        return self.text is not None or not self.pages_asked_for


@dataclass
class _CallRecord:
    kind: str | None = None
    size_bytes: int | None = None


async def _in_thread(work: Callable[[], _T], cancel_event: threading.Event | None = None) -> _T:
    """Run `work` in a thread. A cancelled call still waits for it, because it may be writing in the temp folder."""
    task = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cancel_event is not None:
            cancel_event.set()
        while not task.done():
            # The run's deadline cancels again and again until the call ends.
            with suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        task.exception()
        raise


def _one_line(text: str) -> str:
    return _DOWNLOAD_NOTICE_SANITIZE_RE.sub("", text)


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


def _page_numbers(numbers: list[int]) -> str:
    spans: list[tuple[int, int]] = []
    for number in numbers:
        if spans and spans[-1][1] == number - 1:
            spans[-1] = (spans[-1][0], number)
        else:
            spans.append((number, number))
    listed = ", ".join(str(a) if a == b else f"{a} to {b}" for a, b in spans[:_MAX_LISTED_NAMES])
    more = f" and {len(spans) - _MAX_LISTED_NAMES:,} more places" if len(spans) > _MAX_LISTED_NAMES else ""
    return f"{'page' if len(numbers) == 1 else 'pages'} {listed}{more}"


def _names(names: list[str]) -> str:
    more = len(names) - _MAX_LISTED_NAMES
    return "; ".join(names[:_MAX_LISTED_NAMES]) + (f"; and {more:,} more" if more > 0 else "")


def _ole_kind(data: bytes) -> str:
    sector_bytes = 1 << min(int.from_bytes(data[30:32], "little"), 12)
    directory = (int.from_bytes(data[48:52], "little") + 1) * sector_bytes
    for at in range(directory, len(data), 128):
        for name, kind in _KIND_BY_OLE_STREAM.items():
            if data.startswith(name + b"\0\0", at):
                return kind
    return "other"


def _kind_of(path: Path, name: str) -> tuple[str, str | None]:
    """The kind of the file by its content, and its text when it is plain text."""
    with path.open("rb") as file:
        data = file.read(_MAX_TEXT_BYTES + 1)
        # NUL bytes at the cut may be padding, or may have more text behind them.
        if data.endswith(b"\0"):
            data += file.read()
    if not data:
        return "empty", None
    # A container can hold a whole PDF near its start.
    if b"%PDF-" in data[:_PDF_HEADER_WITHIN_BYTES] and not data.startswith((b"PK", OLE_CFB_MAGIC)):
        return "pdf", None
    # Some servers pad a body to a longer declared length with NUL bytes. In UTF-16 they are parts of characters.
    utf_16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    body = data if utf_16 else data.rstrip(b"\0") or data
    text = decode_plain_text(body[:_MAX_TEXT_BYTES])
    if text is not None:
        controls = sum(text.count(chr(code)) for code in range(32) if chr(code) not in _TEXT_CONTROLS)
        if controls * 100 <= len(text):
            return ("text", sanitize_postgres_text(text)) if len(body) <= _MAX_TEXT_BYTES else ("long_text", None)
    if data.startswith(OLE_CFB_MAGIC):
        return _ole_kind(path.read_bytes()), None
    if data.startswith(b"{\\rtf"):
        return "rtf", None
    mime = filetype.guess_mime(data) or ""
    if mime.startswith("image/"):
        return "image", None
    kind = _KIND_BY_MIME.get(mime, "other")
    return _KIND_BY_ZIP_SUFFIX.get(Path(name).suffix.lower(), kind) if kind == "zip" else kind, None


def _text_of(parsed: IsolatedParserResult) -> str:
    return sanitize_postgres_text(parsed.content) if isinstance(parsed.content, str) else ""


def _pages(images: list[bytes], grids: list[list[int]], first_page: int) -> dict[int, _Page]:
    left = iter(images)
    pages: dict[int, _Page] = {}
    for number, (rows, columns) in enumerate(grids, first_page):
        pictures = list(islice(left, rows * columns))
        pixels = 0
        for picture in pictures:
            with Image.open(io.BytesIO(picture)) as image:
                pixels += image.width * image.height
        pages[number] = _Page(pictures, pixels)
    return pages


class _ReadFile:
    def __init__(
        self,
        downloads_dir: str,
        *,
        refs: OpaqueUrlRefs,
        vision_enabled: bool,
        staged_downloads: Collection[str],
        download_baseline: Collection[str] | None,
        names_before_rename: Mapping[tuple[int, int, int, int], str],
        uses_cell_downloads: Callable[[], bool] | None,
    ) -> None:
        self._downloads_dir = Path(downloads_dir)
        self._refs = refs
        self._vision_enabled = vision_enabled
        self._staged_downloads = staged_downloads
        self._download_baseline = download_baseline
        self._names_before_rename = names_before_rename
        self._uses_cell_downloads = uses_cell_downloads
        # One result only: a scan's pages or a long text take tens of megabytes.
        self._last: tuple[tuple[_RunFile, str, tuple[str, str] | None], _Content] | None = None
        self._turn: int | None = None
        self._turn_left = [_TURN_PICTURES, _TURN_PICTURE_BYTES, _TURN_PICTURE_PIXELS]

    async def handle(self, args: dict[str, Any]) -> ToolResult:
        started = time.monotonic()
        record = _CallRecord()
        outcome: str
        try:
            async with asyncio.timeout(READ_FILE_TIMEOUT_SECONDS):
                result = await self._read(args, record)
            outcome = result.status if result.status != "ok" else "pictures" if result.screenshots else "text"
        except _CannotRead as cannot:
            # Not an error: that would cancel the calls batched after this one.
            result, outcome = ToolResult.ok(self._hidden(cannot.sentence)), cannot.outcome
        except TimeoutError:
            outcome = "timeout"
            result = ToolResult.ok(
                f"The file was not read: it took longer than the {READ_FILE_TIMEOUT_SECONDS:.0f} seconds that "
                "read_file may take."
            )
        except Exception as exc:
            # Neither the error's text nor its traceback: both can quote the file or its name.
            LOG.warning("taskv3 read_file failed", error_type=type(exc).__name__)
            result, outcome = ToolResult.ok("The file was not read: read_file failed while opening it."), "failed"
        LOG.info(
            "taskv3 file read",
            kind=record.kind,
            size_bytes=record.size_bytes,
            outcome=outcome,
            pictures=len(result.screenshots or ()),
            seconds=round(time.monotonic() - started, 2),
        )
        return result

    def _no_pictures(self) -> tuple[str, str] | None:
        """Why the model gets no picture of a file now, for the model and for the log."""
        if not self._vision_enabled:
            return "you get no pictures in this run", "no_vision"
        context = skyvern_context.current()
        # A value can be masked in a text, but nothing can find it in a picture.
        if context is not None and context.model_hidden_values:
            return "this run holds a value that is withheld from you, and a picture could show it", "hidden_value"
        return None

    def _hidden(self, text: str) -> str:
        context = skyvern_context.current()
        text = self._refs.mask(text)
        return context.hide_from_model(text) if context is not None else text

    def _shown(self, name: str) -> str:
        return self._hidden(_one_line(name))

    async def _read(self, args: dict[str, Any], record: _CallRecord) -> ToolResult:
        name = str(args.get("name") or "")
        offset = _read_offset(args)
        if isinstance(offset, str):
            return ToolResult.error(offset, error_class="unsupported_argument")
        page = _read_offset({"offset": args.pop("page", None)})
        if isinstance(page, str):
            return ToolResult.error("page must be a whole number from 1", error_class="unsupported_argument")
        if page:
            args["page"] = page
            if offset:
                return ToolResult.error(
                    "offset goes on in a text and page shows pictures: pass one of them",
                    error_class="unsupported_argument",
                )
        file, inner = await self._find(name)
        record.size_bytes = file.size
        # What is kept has pages, or offers them, only while the model may get pictures.
        key = (file, inner, self._no_pictures())
        content = self._last[1] if self._last is not None and self._last[0] == key else None
        if content is None or not content.answers(page):
            self._last = None
            content = await self._open(file, inner, page, record)
            self._last = (key, content)
        record.kind = content.kind
        if page and not content.total_pages:
            return ToolResult.error(
                self._hidden(f"{content.shown_name} has no pages to show: page is for a PDF or a picture file"),
                error_class="unsupported_argument",
            )
        if page > content.total_pages > 0:
            return ToolResult.error(
                self._hidden(f"page is past the end: {content.shown_name} has {_plural(content.total_pages, 'page')}"),
                error_class="offset_past_end",
            )
        if page or content.text is None:
            return self._show_pages(content, page or 1)
        return await asyncio.to_thread(self._show_text, content, content.text, offset)

    def _header(self, content: _Content, facts: Iterable[str]) -> str:
        return self._hidden(f"[{content.shown_name}: {' '.join((*content.facts, *facts))}]")

    def _show_text(self, content: _Content, text: str, offset: int) -> ToolResult:
        # _window hides the values in the whole text before it cuts.
        windowed = _window(
            self._refs.mask(text),
            offset,
            lambda end, total: (
                f"…[truncated at {end} of {total} chars - call {READ_FILE_TOOL_NAME} again with the same name and "
                f"offset={end} for the next part.]"
            ),
        )
        if isinstance(windowed, ToolResult):
            return windowed
        return ToolResult.ok(f"{self._header(content, ())}\n{windowed[0]}")

    def _show_pages(self, content: _Content, first: int) -> ToolResult:
        whole_turn = [_TURN_PICTURES, _TURN_PICTURE_BYTES, _TURN_PICTURE_PIXELS]
        turn = current_turn()
        if turn is None or turn != self._turn:
            self._turn, self._turn_left = turn, whole_turn
        shown: list[int] = []
        too_large: list[int] = []
        pictures: list[bytes] = []
        number = first
        for number in range(first, first + _MAX_PAGES_PER_CALL + 1):
            page = content.pages.get(number)
            if page is None or number == first + _MAX_PAGES_PER_CALL:
                break
            cost = [len(page.pictures), page.size, page.pixels]
            if any(need > most for need, most in zip(cost, whole_turn, strict=True)):
                too_large.append(number)
                continue
            left = [have - need for have, need in zip(self._turn_left, cost, strict=True)]
            if min(left) < 0:
                break
            self._turn_left = left
            shown.append(number)
            pictures += page.pictures
        facts = []
        turns = file_picture_turns(_TURN_PICTURES - self._turn_left[0])
        if shown:
            facts.append(
                f"{_page_numbers(shown).capitalize()} of {content.total_pages} "
                f"{'is' if len(shown) == 1 else 'are'} attached as {_plural(len(pictures), 'picture')}"
                f"{', in this order' if len(pictures) > 1 else ''}, until you show other pages in a later turn or "
                f"for up to {turns} turns."
            )
            for page_number in shown:
                if (parts := len(content.pages[page_number].pictures)) > 1:
                    facts.append(
                        f"Page {page_number} is in {parts} overlapping parts, from left to right and then down."
                    )
        if too_large:
            facts.append(f"{_page_numbers(too_large).capitalize()} can't be shown: too large for one request.")
        if not shown and not too_large:
            facts.append(
                f"No page is attached: the pictures that fit in one turn are used up. page={first} in your next turn "
                f"shows page {first}."
            )
        elif number <= content.total_pages:
            facts.append(f"page={number} shows the next ones.")
        return ToolResult.ok(self._header(content, facts), screenshots=pictures or None)

    async def _find(self, name: str) -> tuple[_RunFile, str]:
        """The file whose name stands before the first slash, and what stands after it. The name is only ever compared
        with the names of files that the run has."""
        head, _, inner = name.partition("/")
        context = skyvern_context.current()
        attempt_started_at = await get_download_retry_started_at(
            context.organization_id if context else None, resolve_run_download_id(context)
        )
        files = await _in_thread(lambda: self._local_files(attempt_started_at))
        found = self._match(files, head)
        unlisted = ""
        if found is None:
            try:
                in_session, unknown = await self._session_files({file.name for file in files}, attempt_started_at)
                files += in_session
                if unknown:
                    unlisted = (
                        f" The browser session's storage holds {_plural(unknown, 'more file')}. It is not known "
                        "whether this run downloaded any of them."
                    )
            except Exception as exc:
                LOG.warning("taskv3 read_file could not list the session's files", error_type=type(exc).__name__)
                unlisted = " The files in the browser session's storage could not be listed now."
            found = self._match(files, head)
        if found is not None:
            return found, inner
        if not files:
            nothing = "No file was read." if unlisted else "This run has no downloaded file to read."
            raise _CannotRead(f"{nothing}{unlisted}", "no_files")
        raise _CannotRead(
            f"No file was read: {_model_text(_one_line(head), 120)!r} is not the name of one downloaded file. "
            f"The downloaded files are: {_names([self._shown(file.name) for file in files])}.{unlisted}",
            "unknown_name",
        )

    def _match(self, files: list[_RunFile], name: str) -> _RunFile | None:
        for found in (
            [file for file in files if file.name == name],
            [file for file in files if name in (file.shown, self._shown(file.name))],
            [file for file in files if name in file.aliases],
        ):
            if found:
                return found[0] if len(found) == 1 else None
        return None

    def _local_files(self, attempt_started_at: datetime | None) -> list[_RunFile]:
        files = []
        for listed in sorted(list_files_in_directory(self._downloads_dir, attempt_started_at=attempt_started_at)):
            path = Path(listed)
            if path.suffix == BROWSER_DOWNLOADING_SUFFIX or path.name in self._staged_downloads:
                continue
            try:
                identity = _file_identity(listed)
            except OSError:
                continue
            aliases = set()
            if suggested := suggested_download_name(listed):
                aliases |= {suggested, _shown_download_name(suggested), _shown_download_name(path.name, suggested)}
            if browser_name := browser_saved_name(listed):
                aliases.add(browser_name)
            if earlier_name := self._names_before_rename.get(identity):
                aliases |= {earlier_name, _shown_download_name(earlier_name)}
            files.append(_RunFile(path.name, identity, identity[2], frozenset(aliases), path=path))
        return files

    async def _session_files(
        self, local_names: Collection[str], attempt_started_at: datetime | None
    ) -> tuple[list[_RunFile], int]:
        """This run's files that only the browser session's storage holds, and the number of files there that can be
        this run's or an earlier one's."""
        context = skyvern_context.current()
        if context is None or not context.browser_session_id or not context.organization_id:
            return [], 0
        run_id = resolve_run_download_id(context)
        cell_session = self._uses_cell_downloads is not None and self._uses_cell_downloads()
        uris, artifacts = await scope_session_downloads(
            organization_id=context.organization_id,
            browser_session_id=context.browser_session_id,
            run_id=run_id,
            attempt_started_at=attempt_started_at,
            cell_session=cell_session,
            raise_on_lookup_error=True,
        )
        unknown = 0
        if not cell_session:
            # The listing also has the files of earlier runs in this session.
            own = new_downloads(uris, self._download_baseline) if self._download_baseline is not None else set()
            if run_id and not own.issuperset(uris):
                own |= {
                    artifact.uri
                    for artifact in await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
                        run_id=run_id,
                        organization_id=context.organization_id,
                        artifact_type=ArtifactType.DOWNLOAD,
                    )
                    if is_download_timestamp_current(artifact.created_at, attempt_started_at)
                }
            unknown = len(uris) - len(own.intersection(uris)) if self._download_baseline is None else 0
            uris = [uri for uri in uris if uri in own]
        files: dict[str, _RunFile] = {}
        for uri in uris:
            # Named as the download line names it.
            name = os.path.basename(uri)
            if not name or name in local_names or name.endswith(BROWSER_DOWNLOADING_SUFFIX):
                continue
            artifact = artifacts.get(uri)
            size = artifact.file_size if artifact is not None else None
            older: tuple[str, ...] = ()
            if name in files:
                stem, suffix = os.path.splitext(name)
                numbered = next(new for n in count(1) if (new := f"{stem} (older {n}){suffix}") not in files)
                older = (*files[name].older, numbered)
                files[numbered] = replace(files[name], name=numbered, older=())
            aliases = {artifact.download_filename} if artifact is not None and artifact.download_filename else set()
            files[name] = _RunFile(name, (uri,), size, frozenset(aliases), uri=uri, artifact=artifact, older=older)
        return list(files.values()), unknown

    async def _fetch(self, file: _RunFile, folder: Path) -> Path:
        """A copy of the file under a name that says nothing, because the parser logs the name."""
        copy = folder / "input"
        size = file.size
        context = skyvern_context.current()
        organization_id = (context.organization_id if context else None) or ""
        if file.uri is not None and file.artifact is None:
            size = await app.STORAGE.managed_file_size(file.uri, organization_id)
        not_fetched = _CannotRead(
            f"{file.shown} was not read: it could not be fetched from the browser session's storage.", "not_fetched"
        )
        if size is None:
            raise not_fetched
        if size > _MAX_BYTES:
            raise _CannotRead(
                f"{file.shown} can't be read: it is larger than the {_MAX_MB} MB that read_file opens.", "too_large"
            )
        if file.path is not None:
            source = file.path
            await _in_thread(lambda: shutil.copyfile(source, copy))
        elif file.artifact is not None:
            async with verified_cell_download(
                folder, file.artifact, app.STORAGE.retrieve_artifact_to_path
            ) as downloaded:
                if downloaded is None:
                    raise not_fetched
                downloaded.path.replace(copy)
        elif file.uri is not None:
            data = await app.STORAGE.download_managed_file(file.uri, organization_id)
            if data is None:
                raise not_fetched
            await _in_thread(lambda: copy.write_bytes(data))
        return copy

    async def _open(self, file: _RunFile, inner: str, page: int, record: _CallRecord) -> _Content:
        root = folder = Path(make_run_temp_directory("read-file-"))
        try:
            path = await self._fetch(file, folder)
            name, real_name = file.shown, file.name
            facts = []
            if file.older:
                facts.append(
                    f"It is the newest of {len(file.older) + 1} files with this name. The others, the oldest first: "
                    f"{_names([self._shown(older) for older in file.older])}."
                )
            while True:
                kind, text = await _in_thread(partial(_kind_of, path, real_name))
                record.kind = kind
                if kind in _UNREADABLE_KINDS:
                    raise _CannotRead(f"{name} {_UNREADABLE_KINDS[kind]}", kind)
                if kind != "zip":
                    break
                folder = folder / "inside"
                folder.mkdir()
                parsed = await self._parse(path, "zip", name, folder)
                members = {part["file_name"]: Path(part["file_path"]) for part in parsed.files or ()}
                if not inner:
                    return self._listing(name, members, [f"ZIP file with {_plural(len(members), 'file')}.", *facts])
                member = self._member(members, inner)
                if member is None:
                    return self._listing(
                        name, members, [f"ZIP file that holds no file {_model_text(_one_line(inner), 120)!r}.", *facts]
                    )
                real_name, spelled = member
                inner = inner[len(spelled) + 1 :]
                name = f"{name}/{self._shown(real_name)}"
                path = members[real_name].replace(folder / "input")
            if inner and kind != "excel":
                raise _CannotRead(f"{name} holds no files or sheets, so nothing in it can be named.", "no_such_part")
            if kind == "excel":
                return await self._workbook(path, name, inner, folder, facts)
            if text is not None:
                return _Content(name, kind, [f"{_KIND_LABELS[kind]}.", *facts], text=text)
            return await self._document(path, kind, name, page, folder, facts)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def _listing(self, name: str, members: dict[str, Path], facts: list[str]) -> _Content:
        if members:
            facts = [*facts, "These names can be passed to read_file:"]
        return _Content(name, "zip", facts, text="\n".join(f"{name}/{_one_line(member)}" for member in members))

    def _member(self, members: Iterable[str], wanted: str) -> tuple[str, str] | None:
        """The member that `wanted` names, and how it spells it. What follows a slash after it is inside that member."""
        spellings = {
            spelled: member for member in members for spelled in (self._shown(member), _one_line(member), member)
        }
        for spelled in sorted(spellings, key=len, reverse=True):
            if wanted == spelled or wanted.startswith(f"{spelled}/"):
                return spellings[spelled], spelled
        return None

    async def _workbook(self, path: Path, name: str, inner: str, folder: Path, facts: list[str]) -> _Content:
        sheet: str | None = inner or None
        try:
            parsed = await self._parse(path, "excel", name, folder, worksheet=sheet)
        except _CannotRead as cannot:
            if cannot.outcome != "worksheet_not_found":
                raise
            names: list[str] = (await self._parse(path, "excel", name, folder)).metadata.get("sheet_names") or []
            sheet = next((known for known in names if self._shown(known) == inner), None)
            if sheet is None:
                listed = _names([f"{name}/{_one_line(known)}" for known in names])
                raise _CannotRead(
                    f"{name} has no sheet {_model_text(_one_line(inner), 120)!r}."
                    + (f" Its sheets are: {listed}." if names else ""),
                    "no_such_part",
                ) from None
            parsed = await self._parse(path, "excel", name, folder, worksheet=sheet)
        if parsed.kind != "text":
            # A parser service from before `as_csv` leaves the first row out and changes cells.
            raise _CannotRead(f"The sheets of {name} can't be read now.", "as_csv_ignored")
        rows = parsed.metadata["rows"]
        sheets: list[str] | None = parsed.metadata.get("sheet_names")
        sheet = sheet or (sheets[0] if sheets else None)
        facts = [f"{f'Sheet {_one_line(sheet)}' if sheet else 'First sheet'} of a workbook.", *facts]
        facts.append(f"{_plural(rows, 'row')}, the first one included, as CSV." if rows else "It is empty.")
        if sheets is None:
            facts.append("Whether it has other sheets is not known.")
        elif others := [f"{name}/{_one_line(known)}" for known in sheets if known != sheet]:
            facts.append(f"Other sheets: {_names(others)}.")
        return _Content(name, "excel", facts, text=_text_of(parsed))

    async def _document(self, path: Path, kind: str, name: str, page: int, folder: Path, facts: list[str]) -> _Content:
        label = _KIND_LABELS[kind]
        why_not = self._no_pictures()
        if why_not and (kind == "image" or (page and kind == "pdf")):
            raise _CannotRead(
                f"{name}: {label}. It can't be shown, because {why_not[0]}."
                + (" read_file without page gives its text." if kind == "pdf" else ""),
                why_not[1],
            )
        parsed = await self._parse(
            path, kind, name, folder, first_page=min(page, _MAX_PAGE_NUMBER) if kind == "pdf" else 0
        )
        metadata = parsed.metadata
        total = metadata.get("total_pages") or 0
        facts = [f"{label}, {_plural(total, 'page')}." if total else f"{label}.", *facts]
        if filled_in := metadata.get("pages_filled_in"):
            facts.append(
                f"{_plural(filled_in, 'page')} {'has' if filled_in == 1 else 'have'} filled-in form fields. What is "
                "filled in can be missing from what you get here."
            )
        if parsed.images is None:
            text = _text_of(parsed)
            if not text.strip():
                facts.append("No text was found in it.")
            if metadata.get("truncated") and kind == "pdf":
                left_out = (metadata.get("pages_included") or 0) + 1
                facts.append(
                    f"Its text is longer than read_file reads: page {left_out} and what follows are left out."
                    + (f" page={left_out} shows them as pictures." if not why_not else "")
                )
            elif metadata.get("truncated"):
                facts.append("It is longer than read_file reads: its end is left out.")
            if scanned := metadata.get("scanned_pages"):
                facts.append(
                    f"Little or no text on {_page_numbers(scanned)}."
                    + (f" page={scanned[0]} shows page {scanned[0]} as a picture." if not why_not else "")
                )
            return _Content(name, kind, facts, text=text, total_pages=total)
        first_page = metadata.get("first_page")
        if page > 1 and kind == "pdf" and first_page is None:
            raise _CannotRead(f"The pages of {name} from page {page} on can't be shown now.", "first_page_ignored")
        if kind == "pdf" and not page:
            reason = {"empty": "It has no text", "token_limit": "Its text is longer than read_file reads"}.get(
                str(metadata.get("ocr_reason")), "The text stored in it is garbled"
            )
            if why_not:
                raise _CannotRead(
                    f"{' '.join((f'{name}:', *facts))} {reason}, and its pages can't be shown, because {why_not[0]}.",
                    why_not[1],
                )
            facts.append(f"{reason}, so its pages come as pictures.")
        pages = await asyncio.to_thread(_pages, parsed.images, metadata["page_grids"], first_page or 1)
        return _Content(name, kind, facts, pages=pages, total_pages=total, pages_asked_for=bool(page))

    async def _parse(
        self, path: Path, kind: str, name: str, folder: Path, *, worksheet: str | None = None, first_page: int = 0
    ) -> IsolatedParserResult:
        """Parse with the shared parser. `first_page` asks for a PDF's pages as pictures instead of its text."""
        max_output_mb = _MAX_TEXT_MB if kind == "excel" else _MAX_MB
        limits = ParserLimits(
            max_input_bytes=_MAX_BYTES,
            max_output_bytes=max_output_mb * 1024 * 1024,
            max_tokens=MAX_FILE_PARSE_INPUT_TOKENS,
            max_pdf_ocr_pages=1 if self._no_pictures() else _MAX_PAGES_PER_CALL,
            pdf_memory_bytes=settings.PDFPLUMBER_MAX_MEMORY_BYTES,
            pdf_result_bytes=_MAX_BYTES,
            timeout_seconds=READ_FILE_TIMEOUT_SECONDS,
            max_table_rows=settings.FILE_PARSER_MAX_ROWS,
            max_table_cells=settings.FILE_PARSER_MAX_CELLS,
            max_table_decoded_bytes=settings.FILE_PARSER_MAX_DECODED_BYTES,
        )
        try:
            # Where the isolated parser runs, a file is never parsed in this process, also not when it fails (ADR 0034).
            if target := settings.FILE_PARSER_SERVICE_TARGET.strip():
                return await self._parse_in_service(target, path, kind, worksheet, first_page, limits, folder)
            return await self._parse_in_child(path, kind, worksheet, first_page, limits, folder)
        except IsolatedFileParserError as exc:
            code = exc.code or "unavailable"
        except CappedSubprocessError as exc:
            code = "parse_limit_exceeded" if hit_resource_limit(exc) else exc.kind
        too_much = "can't be read: opening it takes more memory, time or rows than read_file may use."
        sentence = {
            "unavailable": "was not read: the service that opens such files can't be reached now.",
            "no_headroom": "was not read: there is not enough free memory to open it now.",
            "output_too_large": (
                f"can't be read: its content is larger than the {max_output_mb} MB that read_file opens."
            ),
            "parse_limit_exceeded": too_much,
            "timeout": too_much,
        }.get(
            code,
            "can't be read: the parser could not open it. It may be damaged or protected"
            + (", or hold more than 1,000 files and folders." if kind == "zip" else "."),
        )
        raise _CannotRead(f"{name} {sentence}", code)

    @staticmethod
    async def _parse_in_service(
        target: str,
        path: Path,
        kind: str,
        worksheet: str | None,
        first_page: int,
        limits: ParserLimits,
        folder: Path,
    ) -> IsolatedParserResult:
        return await parse_file_remotely(
            target,
            path,
            file_name=path.name,
            configured_file_type=kind,
            worksheet=worksheet,
            force_ocr=bool(first_page),
            # Its own folder, because a failed call deletes it.
            output_dir=folder / "parsed",
            timeout_seconds=limits.timeout_seconds,
            max_input_bytes=limits.max_input_bytes,
            max_output_bytes=limits.max_output_bytes,
            max_tokens=limits.max_tokens,
            max_pdf_ocr_pages=limits.max_pdf_ocr_pages,
            pdf_memory_bytes=limits.pdf_memory_bytes,
            pdf_result_bytes=limits.pdf_result_bytes,
            first_page=first_page or 1,
            as_csv=True,
        )

    @staticmethod
    async def _parse_in_child(
        path: Path, kind: str, worksheet: str | None, first_page: int, limits: ParserLimits, folder: Path
    ) -> IsolatedParserResult:
        cancel_event = threading.Event()

        def parse() -> IsolatedParserResult:
            payload = run_in_capped_subprocess(
                parse_file_plain,
                str(path),
                path.name,
                kind,
                worksheet,
                bool(first_page),
                asdict(limits),
                str(folder),
                first_page or 1,
                True,
                memory_limit_bytes=limits.pdf_memory_bytes,
                max_result_bytes=limits.max_output_bytes + 1024 * 1024,
                timeout_seconds=limits.timeout_seconds,
                result_memory_factor=1,
                cancel_event=cancel_event,
                env=credential_free_env(),
                log_stderr=False,
            )
            if error_code := payload.get("error_code"):
                raise IsolatedFileParserError("The parser refused the file", code=error_code)
            kind_of_result, parts = payload["kind"], payload["parts"]
            root = folder.resolve()
            return IsolatedParserResult(
                payload["file_type"],
                payload["detection_source"],
                kind_of_result,
                payload["metadata"],
                content=parts[0]["data"].decode() if kind_of_result == "text" else None,
                images=[part["data"] for part in parts] if kind_of_result == "images" else None,
                files=[
                    {"file_name": part["name"], "file_path": part["path"]}
                    for part in parts
                    if Path(part["path"]).resolve().is_relative_to(root)
                ]
                if kind_of_result == "files"
                else None,
            )

        return await _in_thread(parse, cancel_event)


def build_read_file_tool(
    downloads_dir: str,
    *,
    refs: OpaqueUrlRefs,
    vision_enabled: bool,
    staged_downloads: Collection[str],
    # What the browser session held when the block started; None when that is not known.
    download_baseline: Collection[str] | None,
    # The names that files had before they were recorded, by the file's identity.
    names_before_rename: Mapping[tuple[int, int, int, int], str],
    uses_cell_downloads: Callable[[], bool] | None,
) -> ToolSpec:
    reader = _ReadFile(
        downloads_dir,
        refs=refs,
        vision_enabled=vision_enabled,
        staged_downloads=staged_downloads,
        download_baseline=download_baseline,
        names_before_rename=names_before_rename,
        uses_cell_downloads=uses_cell_downloads,
    )
    properties: dict[str, Any] = {
        "name": {"type": "string"},
        "offset": {"type": "integer", "description": "Where to go on in a long text."},
    }
    if vision_enabled:
        properties["page"] = {"type": "integer", "description": "Show a PDF's pages from this one on as pictures."}
    return ToolSpec(
        name=READ_FILE_TOOL_NAME,
        description=_DESCRIPTION.format(pdf=_PDF_WITH_PICTURES if vision_enabled else _PDF_WITHOUT_PICTURES),
        parameters={"type": "object", "properties": properties, "required": ["name"]},
        handler=reader.handle,
        compactable=True,
        reads_file=True,
    )
