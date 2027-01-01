"""Read the text of one Drive file for a step: Google exports its own documents, and Skyvern reads the other files."""

from __future__ import annotations

import asyncio
import codecs
import tempfile
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

import filetype
import structlog

from skyvern.config import settings
from skyvern.constants import FILE_PARSE_STEP_TIMEOUT_SECONDS, MAX_FILE_PARSE_INPUT_TOKENS
from skyvern.exceptions import DownloadFileMaxSizeExceeded
from skyvern.file_parser.client import IsolatedFileParserError, parse_file_remotely
from skyvern.file_parser.transport import MAX_PARSER_INPUT_BYTES, MAX_PARSER_OUTPUT_BYTES
from skyvern.forge.sdk.integrations.action_inputs import text_input
from skyvern.forge.sdk.integrations.catalog import DRIVE_READ_MAX_CHARS
from skyvern.forge.sdk.services import google_drive_service
from skyvern.forge.sdk.services.google_drive_service import GOOGLE_DOC_MIME_TYPE, GoogleDriveAPIError
from skyvern.forge.sdk.utils.pdf_parser import (
    PdfExtractStats,
    extract_docx_file,
    extract_pdf_file,
    pages_not_read_note,
    scrambled_text_layer_reason,
)
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text

LOG = structlog.get_logger()

_MAX_FILE_MB = 50
_PARSED_TYPES = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}
_OTHER_TYPES = (
    google_drive_service.GOOGLE_WORKSPACE_MIME_PREFIX,
    "image/",
    "video/",
    "audio/",
    # Word files with macros and templates: their first bytes are those of a .docx, but the Word reader refuses them.
    "application/vnd.ms-word.",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
)
_NOT_READABLE = (
    "Skyvern can read Google Docs, PDF files, Word files (.docx) and text files, and this is none of them. For a "
    "Google Sheet, use the Google Sheets action that reads rows"
)
_UNREADABLE = (
    "Skyvern could not read this file. It may be damaged, too large or protected with a password. If it opens "
    "normally, try again"
)


async def read_drive_file(*, access_token: str, inputs: Mapping[str, Any]) -> dict[str, Any]:
    file = text_input(inputs, "file_id")
    try:
        item = await google_drive_service.get_item(access_token=access_token, item=file)
        text = await _text(access_token, file, item.get("mimeType") or "")
    except GoogleDriveAPIError as error:
        raise google_drive_service.folder_action_error(error, "read_file") from None
    except DownloadFileMaxSizeExceeded:
        raise ValueError(f"this file is larger than the {_MAX_FILE_MB} MB that Skyvern can read") from None
    return {
        "id": item["id"],
        "name": item.get("name"),
        "web_view_link": item.get("webViewLink"),
        **google_drive_service.text_part(text, inputs, DRIVE_READ_MAX_CHARS),
    }


async def _text(access_token: str, file: str, mime_type: str) -> str:
    if mime_type == "application/vnd.google-apps.shortcut":
        raise ValueError("this is a shortcut to another file. Choose the file itself")
    if mime_type != GOOGLE_DOC_MIME_TYPE and mime_type.startswith(_OTHER_TYPES):
        raise ValueError(_NOT_READABLE)
    reference = google_drive_service.extract_item_reference(file)
    with tempfile.TemporaryDirectory() as directory:
        download = partial(
            google_drive_service.download_file,
            access_token=access_token,
            file_id=reference.file_id,
            resource_key=reference.resource_key,
            output_dir=directory,
            max_size_mb=_MAX_FILE_MB,
        )
        try:
            path = Path(await download())
        except GoogleDriveAPIError as error:
            # Google exports at most 10 MB, and the Markdown of a document holds its pictures.
            if error.code != "exportSizeLimitExceeded":
                raise
            path = Path(await download(export_mime_type="text/plain"))
        # The program that uploaded a file can have stored a PDF or Word file under any type.
        kind = filetype.guess(str(path))
        if file_type := (kind and _PARSED_TYPES.get(kind.mime)) or _PARSED_TYPES.get(mime_type):
            return await _parsed_text(path, file_type)
        return await asyncio.to_thread(_plain_text, path, mime_type)


def _plain_text(path: Path, mime_type: str) -> str:
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16", errors="replace")
    elif b"\0" in data or data.startswith(b"{\\rtf"):
        raise ValueError(_NOT_READABLE)
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("utf-8-sig", errors="replace")
            special_characters = len(text) - len(text.encode("ascii", errors="ignore"))
            if text.count("\ufffd") * 2 > special_characters:
                # An older Windows file. Guessing among all encodings reads the pound sign of a short text as Japanese.
                text = data.decode("cp1252", errors="replace")
    if mime_type == GOOGLE_DOC_MIME_TYPE:
        # The export puts each picture on one line of its own at the end: [image1]: <data:image/png;base64,...>
        lines = text.split("\n")
        text = "\n".join(line for line in lines if not (line.startswith("[") and "]: <data:image/" in line))
    return sanitize_postgres_text(text)


async def _parsed_text(path: Path, file_type: str) -> str:
    stats = PdfExtractStats()
    try:
        if target := settings.FILE_PARSER_SERVICE_TARGET.strip():
            # Where the isolated parser runs, a file is never parsed in this process, also not when it fails (ADR 0034).
            result = await parse_file_remotely(
                target,
                path,
                file_name=f"file.{file_type}",
                configured_file_type=file_type,
                worksheet=None,
                force_ocr=False,
                output_dir=path.parent / "parsed",
                timeout_seconds=FILE_PARSE_STEP_TIMEOUT_SECONDS,
                max_input_bytes=MAX_PARSER_INPUT_BYTES,
                max_output_bytes=MAX_PARSER_OUTPUT_BYTES,
                max_tokens=MAX_FILE_PARSE_INPUT_TOKENS,
                max_pdf_ocr_pages=1,
                pdf_memory_bytes=settings.PDFPLUMBER_MAX_MEMORY_BYTES,
                pdf_result_bytes=settings.PDFPLUMBER_MAX_RESULT_BYTES,
            )
            # A PDF without usable text comes back as pictures of its pages.
            text = result.content if isinstance(result.content, str) else ""
            stats.page_count = result.metadata.get("total_pages") or 0
            stats.pages_included = result.metadata.get("pages_included") or 0
            stats.pages_maybe_scanned = result.metadata.get("pages_maybe_scanned") or 0
            stats.truncated = bool(
                result.metadata.get("truncated") or result.metadata.get("ocr_reason") == "token_limit"
            )
        else:
            extract = (
                # The child process that reads a Word file has a limit of its own.
                partial(extract_docx_file, max_tokens=0, stats=stats)
                if file_type == "docx"
                else partial(extract_pdf_file, max_tokens=MAX_FILE_PARSE_INPUT_TOKENS, stats=stats)
            )
            text = await asyncio.wait_for(
                asyncio.to_thread(extract, str(path), "Drive file"), FILE_PARSE_STEP_TIMEOUT_SECONDS
            )
            scrambled = await asyncio.to_thread(scrambled_text_layer_reason, text) if file_type == "pdf" else None
            if scrambled:
                text = ""
    except Exception as error:
        # An error's text can quote the file. What the parser service puts before the colon is its own code.
        reason = str(error).partition(":")[0] if isinstance(error, IsolatedFileParserError) else None
        LOG.warning(
            "A Drive file could not be parsed", file_type=file_type, error_type=type(error).__name__, reason=reason
        )
        raise ValueError(_UNREADABLE) from None
    if not text.strip():
        raise ValueError(
            _UNREADABLE if stats.truncated else "Skyvern found no text in this file. Its pages may be scanned pictures"
        )
    notes = []
    if stats.truncated and stats.page_count:
        notes.append(pages_not_read_note(stats.page_count, first_page_over_token_limit=stats.pages_included + 1))
    elif stats.truncated:
        notes.append("This file is too long to read whole. This is its first part.")
    if stats.pages_maybe_scanned:
        notes.append(
            f"Pages with little or no text: {stats.pages_maybe_scanned} of {stats.page_count}. They may be scanned "
            "pictures, which Skyvern did not read."
        )
    return f"[{' '.join(filter(None, notes))}]\n\n{text}" if notes else text
