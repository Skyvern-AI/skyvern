import asyncio
import base64
import tempfile
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote

from fastapi import HTTPException

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.base import StreamingArtifactStorage
from skyvern.forge.sdk.artifact.storage.unique_pdfs import settle
from skyvern.forge.sdk.schemas.files import FilePage, FilePages, UploadedFile
from skyvern.forge.sdk.services.browser_session_artifacts import (
    browser_session_artifact_access,
    child_run_artifact_access,
)
from skyvern.forge.sdk.utils.capped_subprocess import CappedSubprocessError
from skyvern.forge.sdk.utils.pdf_parser import render_pdf_pages_for_viewer
from skyvern.services import uploaded_file_service
from skyvern.utils.redacted_input_values import redacted_value_leaves

FILE_NO_LONGER_AVAILABLE = "File is no longer available"
_NO_PAGES = "The pages of this file cannot be shown."
_PAGES_PER_ANSWER = 3
_SLOT_WAIT_SECONDS = 20
_slots = asyncio.Semaphore(2)


async def get_run_upload(file_id: str, workflow_run_id: str, organization_id: str) -> UploadedFile:
    """The uploaded file, for a caller who may read the files of the run that it was given to."""
    run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id, organization_id=organization_id
    )
    upload = await app.DATABASE.uploaded_files.get_uploaded_file(file_id=file_id, organization_id=organization_id)
    if (
        run is None
        or upload is None
        or uploaded_file_service.is_past_retention(upload)
        or upload.run_id not in (None, workflow_run_id)
        or (upload.run_id is None and not await _run_was_given(workflow_run_id, upload))
    ):
        raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE)
    access = await browser_session_artifact_access(
        organization_id, workflow_run_id=workflow_run_id, workflow_run=run, include_run_tasks=True
    )
    if not access.allowed or not (await child_run_artifact_access(organization_id, workflow_run_id)).allowed:
        raise HTTPException(status_code=403, detail="Artifact access denied")
    return upload


async def _run_was_given(workflow_run_id: str, upload: UploadedFile) -> bool:
    parameters = await app.DATABASE.workflow_runs.get_workflow_run_parameters(workflow_run_id=workflow_run_id)
    # The storage address and a presigned address of the file both end with its key.
    key = "/" + upload.storage_uri.split("/", 3)[-1]
    return any(
        value == upload.file_id or unquote(value.split("?", 1)[0]).endswith(key)
        for _, parameter in parameters
        for value in redacted_value_leaves(parameter.value)
    )


def _draw_pages(data: bytes, first_page: int, file_id: str, cancel_event: threading.Event) -> FilePages:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "input.pdf"
        path.write_bytes(data)
        pictures, page_count = render_pdf_pages_for_viewer(
            str(path), first_page, _PAGES_PER_ANSWER, file_id, cancel_event
        )
    return FilePages(
        page_count=page_count,
        pages=[
            FilePage(
                page=page,
                width=width,
                height=height,
                image=f"data:image/webp;base64,{base64.b64encode(picture).decode('ascii')}",
                words=words,
            )
            for page, width, height, picture, words in pictures
        ],
    )


@asynccontextmanager
async def _slot() -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(_SLOT_WAIT_SECONDS):
            await _slots.acquire()
    except TimeoutError:
        raise HTTPException(status_code=503, detail=_NO_PAGES) from None
    try:
        yield
    finally:
        _slots.release()


async def _may_hold_a_readable_pdf(artifact: Artifact) -> bool:
    if artifact.artifact_type not in (ArtifactType.DOWNLOAD, ArtifactType.PDF):
        return False
    size = artifact.file_size
    storage = app.STORAGE
    if size is None and isinstance(storage, StreamingArtifactStorage) and storage.can_verify_artifact(artifact):
        version = await storage.stat_artifact(artifact)
        size = version.size if version else None
    return size is None or size <= settings.BROWSER_DOWNLOAD_MAX_FILE_SIZE_BYTES


async def get_pages(source: Artifact | UploadedFile, first_page: int) -> FilePages:
    # An upload was measured when it came in.
    if isinstance(source, Artifact) and not await _may_hold_a_readable_pdf(source):
        raise HTTPException(status_code=422, detail=_NO_PAGES)
    async with _slot():
        if isinstance(source, Artifact):
            file_id = source.artifact_id
            data = await app.ARTIFACT_MANAGER.retrieve_artifact(source)
        else:
            file_id = source.file_id
            data = await app.STORAGE.download_managed_file(source.storage_uri, source.organization_id)
        if not data:
            raise HTTPException(status_code=404, detail=FILE_NO_LONGER_AVAILABLE)
        cancel_event = threading.Event()
        drawing = asyncio.ensure_future(asyncio.to_thread(_draw_pages, data, first_page, file_id, cancel_event))
        try:
            return await asyncio.shield(drawing)
        except asyncio.CancelledError:
            # The thread goes on after a cancellation, so the slot stays taken until its child has been stopped.
            cancel_event.set()
            await settle(drawing)
            raise
        except CappedSubprocessError as exc:
            status_code = 503 if exc.kind == "no_headroom" else 422
            raise HTTPException(status_code=status_code, detail=_NO_PAGES) from None
