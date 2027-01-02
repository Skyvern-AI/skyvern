from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, TypeVar

import aiofiles

from skyvern.constants import BROWSER_CELL_DOWNLOAD_ARTIFACT_ID_PREFIX, BROWSER_CELL_DOWNLOAD_URI_SEGMENT
from skyvern.exceptions import DownloadCopyError
from skyvern.utils.stoppable_file import StoppableFile

if TYPE_CHECKING:
    from skyvern.forge.sdk.artifact.models import Artifact

_CELL_DOWNLOAD_URI = re.compile(
    rf"(?:s3|azure)://[^/]+/v1/[^/]+/[^/]+/browser_sessions/[^/]+{BROWSER_CELL_DOWNLOAD_URI_SEGMENT}"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/[^/]+"
)
_CELL_DOWNLOAD_ID = re.compile(rf"{BROWSER_CELL_DOWNLOAD_ARTIFACT_ID_PREFIX}[0-9]+")
CELL_DOWNLOAD_COPIES = ".cell-downloads"

_T = TypeVar("_T")


def is_browser_cell_download_uri(uri: str) -> bool:
    return _CELL_DOWNLOAD_URI.fullmatch(uri) is not None


def is_browser_cell_download_artifact(artifact_id: str, uri: str) -> bool:
    return _CELL_DOWNLOAD_ID.fullmatch(artifact_id) is not None and is_browser_cell_download_uri(uri)


def browser_cell_download_artifact_id(uri: str) -> str:
    # Generated numeric artifact IDs have no leading zero.
    return f"{BROWSER_CELL_DOWNLOAD_ARTIFACT_ID_PREFIX}{uuid.uuid5(uuid.NAMESPACE_URL, uri).int}"


def is_cell_download_copy(file: str) -> bool:
    folder = Path(file).parent
    return folder.parent.name == CELL_DOWNLOAD_COPIES and _CELL_DOWNLOAD_ID.fullmatch(folder.name) is not None


def _get_cell_download_copy(run_dir: Path, artifact_id: str) -> Path | None:
    if not _CELL_DOWNLOAD_ID.fullmatch(artifact_id):
        return None
    folder = run_dir / CELL_DOWNLOAD_COPIES / artifact_id
    if not folder.is_dir() or not folder.resolve().is_relative_to(run_dir.resolve()):
        return None
    return next((path for path in folder.iterdir() if path.is_file() and not path.is_symlink()), None)


class CellDownloadFile(NamedTuple):
    path: Path
    is_copy: bool


@contextmanager
def local_disk_errors(filename: str) -> Iterator[None]:
    try:
        yield
    except OSError as error:
        raise DownloadCopyError(filename, error) from error


async def write_download_copy(chunks: AsyncIterator[bytes], path: Path, filename: str) -> None:
    """Write the chunks to ``path``. A failed write raises DownloadCopyError; a failed read raises its own error."""
    with local_disk_errors(filename):
        file = await aiofiles.open(path, "wb")
    try:
        async for chunk in chunks:
            with local_disk_errors(filename):
                await file.write(chunk)
    finally:
        # Closing writes out what is still buffered.
        with local_disk_errors(filename):
            await file.close()


@asynccontextmanager
async def verified_cell_download(
    run_dir: Path, artifact: Artifact, retrieve_to_path: Callable[[Artifact, Path], Awaitable[bool]]
) -> AsyncIterator[CellDownloadFile | None]:
    """A scoped registered download on local disk, after its size and SHA-256 matched there.

    A file that is not yet a published copy is deleted on exit unless publish_cell_download_copy moved it.
    """
    size = artifact.file_size
    checksum = artifact.checksum
    filename = Path(artifact.uri).name
    stop = threading.Event()
    if size is None or size < 0 or not checksum:
        yield None
        return

    def matches(path: Path) -> bool:
        with StoppableFile(path, stop) as file:
            if os.fstat(file.fileno()).st_size != size:
                return False
            return hashlib.file_digest(file, "sha256").hexdigest() == checksum

    def find_copy() -> Path | None:
        try:
            copy = _get_cell_download_copy(run_dir, artifact.artifact_id)
            return copy if copy is not None and matches(copy) else None
        except OSError:
            return None

    async def in_thread(check: Callable[[], _T]) -> _T:
        try:
            return await asyncio.to_thread(check)
        except asyncio.CancelledError:
            stop.set()
            raise

    if (copy := await in_thread(find_copy)) is not None:
        yield CellDownloadFile(copy, is_copy=True)
        return

    copies = run_dir / CELL_DOWNLOAD_COPIES
    if not copies.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("cell download copy escaped its run directory")
    with local_disk_errors(filename):
        copies.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, name = tempfile.mkstemp(dir=copies)
        os.close(descriptor)
    staged = Path(name)
    try:
        verified = await retrieve_to_path(artifact, staged)
        if verified:
            with local_disk_errors(filename):
                verified = await in_thread(lambda: matches(staged))
        yield CellDownloadFile(staged, is_copy=False) if verified else None
    finally:
        staged.unlink(missing_ok=True)


def publish_cell_download_copy(run_dir: Path, artifact_id: str, filename: str, source: Path) -> Path:
    """Move a verified file to the private consumer copy identified by the already registered artifact."""
    if (
        not _CELL_DOWNLOAD_ID.fullmatch(artifact_id)
        or filename in {"", ".", ".."}
        or "/" in filename
        or "\\" in filename
    ):
        raise ValueError("invalid cell download copy")
    folder = run_dir / CELL_DOWNLOAD_COPIES / artifact_id
    if not folder.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("cell download copy escaped its run directory")
    existing = _get_cell_download_copy(run_dir, artifact_id)
    file = folder / filename
    with local_disk_errors(filename):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        source.replace(file)
    if existing is not None and existing != file:
        existing.unlink(missing_ok=True)
    return file


def replace_file_extension(path: str, extension: str) -> str:
    normalized_extension = extension.lstrip(".")
    if not normalized_extension:
        return path
    stem, _ = os.path.splitext(path)
    return f"{stem}.{normalized_extension}"
