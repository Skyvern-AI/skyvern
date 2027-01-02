"""
Utility functions for PDF parsing with fallback support.

This module provides robust PDF parsing that tries pypdf first and falls back
to pdfplumber if pypdf fails, ensuring maximum compatibility with various PDF formats.
A page tree past pypdf's depth limit is first read again with pypdf in a capped child.
For image-based/scanned PDFs where text extraction yields no content, pages can be
rendered as images via render_pdf_pages_for_model for vision-LLM OCR. A text layer that
is non-empty but glyph-scrambled needs the same OCR fallback; scrambled_text_layer_reason
identifies it.
"""

import os
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any, NamedTuple, TypeVar, TypeVarTuple, Unpack

import structlog
from pypdf import PageObject, PdfReader

from skyvern.constants import (
    FILE_PARSE_STEP_TIMEOUT_SECONDS,
    MAX_FILE_PARSE_INPUT_TOKENS,
    MAX_PDF_OCR_PAGES,
    PDF_OCR_FALLBACK_RENDER_RESOLUTION,
    PDF_OCR_RENDER_RESOLUTION,
)
from skyvern.exceptions import PDFParsingError
from skyvern.forge.sdk.utils import docx_child, pdfplumber_child, pypdf_child
from skyvern.forge.sdk.utils.capped_subprocess import CappedSubprocessError, run_in_capped_subprocess
from skyvern.forge.sdk.utils.pdf_form_fields import FormScan, scan_form
from skyvern.forge.sdk.utils.pypdf_limits import hit_pypdf_page_tree_depth_limit, hit_pypdf_size_limit
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.utils.token_counter import count_tokens

LOG = structlog.get_logger(__name__)

_T = TypeVar("_T")
_Ts = TypeVarTuple("_Ts")

# o200k averages about 4 characters a token in English prose, so a child that stops reading pages at 8 characters
# per allowed token still returns every page the token cap keeps; the exact cut happens in the parent.
_CHARS_PER_TOKEN_STOP = 8


@dataclass
class PdfExtractStats:
    page_count: int = 0
    truncated: bool = False
    pages_included: int = 0
    # Pages read without finding any text, or with a picture and next to no text.
    pages_maybe_scanned: int = 0
    # The numbers of those pages, from 1.
    scanned_pages: list[int] = field(default_factory=list)
    # Pages with a filled-in form field. None when that is not known.
    pages_filled_in: int | None = None


class RenderedPages(NamedTuple):
    pictures: list[bytes]
    grids: list[tuple[int, int]]  # (rows, columns) for each rendered page; pictures holds rows * columns for it
    total_pages: int  # of the document, also when max_pages stopped the render


class _ResultLimit(NamedTuple):
    max_bytes: int
    memory_factor: int


# A result is capped in pickled bytes, but the parent holds it decoded: word dicts take 5.9x for real words and up to
# 6.4x for crafted ones on Python 3.11, word tuples up to 12.7x, text with astral characters up to 6x, and page images
# 1x because they are read straight into their final buffer.
_PAGE_COUNT_RESULT = _ResultLimit(64 * 1024, 6)
_TEXT_RESULT = _ResultLimit(32 * 1024 * 1024, 6)
_UPRIGHT_WORDS_RESULT = _ResultLimit(32 * 1024 * 1024, 7)
_PAGE_IMAGES_MEMORY_FACTOR = 1
_VIEWER_PAGES_RESULT = _ResultLimit(16 * 1024 * 1024, 13)
# 150 dpi for a letter page.
_VIEWER_LONG_EDGE_PIXELS = 1650
_VIEWER_BUDGET_SECONDS = 30.0
# Without TIKTOKEN_CACHE_DIR, which litellm points at its bundled copy, a child downloads the token encoding.
_CREDENTIAL_FREE_ENV_NAMES = ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT", "TIKTOKEN_CACHE_DIR")
# Fallback text is read up to this many characters; the child also stops before a page that would push the pickled
# text past _TEXT_RESULT, so the page that crosses a limit is cut instead of failing the whole parse.
_TEXT_CHAR_LIMIT = _TEXT_RESULT.max_bytes // 4

# A font whose ToUnicode map is wrong substitutes its glyphs out of an unrelated Unicode
# block. Latin Extended-A/B and the private-use area are where those substitutions land;
# a Latin-script document's own characters only appear there as in-word diacritics.
_REMAPPED_GLYPH_RANGES: tuple[tuple[int, int], ...] = ((0x0100, 0x024F), (0xE000, 0xF8FF), (0xFFFD, 0xFFFD))
# Below these floors the shares computed from the text layer are too noisy to act on.
_MIN_TEXT_LAYER_CHARS = 40
_MIN_TEXT_LAYER_WORDS = 10
_MIN_REMAPPED_GLYPHS = 8
_MIN_ISOLATED_WORDS = 3
# A remapped number is a run of glyphs; a checkbox or bullet drawn from an icon font is a
# single glyph standing alone. Only runs count, so an ordinary form keeps its text layer.
_MIN_ISOLATED_WORD_LENGTH = 2
# Diacritics sit inside words next to ASCII letters, so a legitimately accented language
# keeps this share low (measured ~0.3 for Vietnamese, 0.0 for Polish/Czech/Turkish) while a
# scrambled digit run is a whole word of nothing else (~0.9).
_MIN_ISOLATED_GLYPH_SHARE = 0.6
# Non-Latin scripts are read as-is: their characters fall outside the ranges above, so the
# shares would be measuring the wrong thing.
_MIN_ASCII_LETTER_SHARE = 0.5


def credential_free_env() -> dict[str, str]:
    """What an interpreter needs to start, and none of this process's credentials."""
    return {name: os.environ[name] for name in _CREDENTIAL_FREE_ENV_NAMES if name in os.environ}


def _is_remapped_glyph(char: str) -> bool:
    code_point = ord(char)
    return any(start <= code_point <= end for start, end in _REMAPPED_GLYPH_RANGES)


def _is_isolated_word(word: str) -> bool:
    return (
        len(word) >= _MIN_ISOLATED_WORD_LENGTH
        and any(_is_remapped_glyph(char) for char in word)
        and not any(char.isascii() and char.isalnum() for char in word)
    )


def scrambled_text_layer_reason(text: str) -> str | None:
    """Return why a PDF text layer looks glyph-scrambled, or None if it can be trusted.

    A subset font with a broken ToUnicode map keeps the document's layout and its ASCII
    words but replaces whole runs — typically every digit — with characters from an
    unrelated Unicode block, so the extracted text is plausible-looking and wrong.
    """
    words = text.split()
    if len(words) < _MIN_TEXT_LAYER_WORDS:
        return None
    if sum(1 for char in text if not char.isspace()) < _MIN_TEXT_LAYER_CHARS:
        return None

    # Remapped glyphs are Latin letters to str.isalpha, so counting them here would let the
    # corruption vote on which script the document is written in — and a page of scrambled
    # numbers would read as non-Latin and escape every check below.
    letters = [char for char in text if char.isalpha() and not _is_remapped_glyph(char)]
    if letters and sum(1 for char in letters if char.isascii()) / len(letters) < _MIN_ASCII_LETTER_SHARE:
        return None

    remapped_glyphs = sum(1 for char in text if _is_remapped_glyph(char))
    if remapped_glyphs < _MIN_REMAPPED_GLYPHS:
        return None

    isolated_words = [word for word in words if _is_isolated_word(word)]
    if len(isolated_words) < _MIN_ISOLATED_WORDS:
        return None

    isolated_glyphs = sum(1 for word in isolated_words for char in word if _is_remapped_glyph(char))
    isolated_share = isolated_glyphs / remapped_glyphs
    if isolated_share < _MIN_ISOLATED_GLYPH_SHARE:
        return None

    return (
        f"{len(isolated_words)} of {len(words)} words in the PDF text layer are built only from characters "
        f"outside the document's script ({isolated_share:.0%} of the {remapped_glyphs} such characters found), "
        "which means the embedded font maps its glyphs to the wrong code points"
    )


def _fallback_parsers(
    pypdf_error: BaseException, pypdf_reader: Callable[..., _T], pdfplumber_reader: Callable[..., _T]
) -> list[tuple[str, Callable[..., _T]]]:
    if hit_pypdf_page_tree_depth_limit(pypdf_error):
        return [("pypdf", pypdf_reader), ("pdfplumber", pdfplumber_reader)]
    return [("pdfplumber", pdfplumber_reader)]


def _stops_fallback(fallback: str, error: Exception) -> bool:
    # A size limit the retry hits fails closed, as one hit in the parent does.
    return (
        fallback == "pypdf"
        and isinstance(error, CappedSubprocessError)
        and error.error_type == pypdf_child.PypdfSizeLimitError.__name__
    )


def _pdfplumber_error_text(fallback_errors: dict[str, str]) -> str:
    if "pdfplumber" in fallback_errors:
        return fallback_errors["pdfplumber"]
    return f"not attempted; the pypdf retry with a deeper page-tree limit failed: {fallback_errors['pypdf']}"


def _size_limit_failure(identifier: str, pypdf_error: Exception) -> PDFParsingError:
    LOG.warning(
        "PDF exceeds a pypdf size limit that pdfplumber lacks, not falling back to pdfplumber",
        file_identifier=identifier.partition("?")[0],
        error=str(pypdf_error),
        error_type=type(pypdf_error).__name__,
    )
    return PDFParsingError(
        file_identifier=identifier,
        pypdf_error=str(pypdf_error),
        pdfplumber_error="not attempted: the PDF exceeds a size limit",
    )


def _run_parser_child(
    func: Callable[[Unpack[_Ts]], _T],
    *args: Unpack[_Ts],
    result: _ResultLimit,
    log_identifier: str,
    started_at: float,
    budget_seconds: float | None = None,
    memory_limit_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
    env: Mapping[str, str] | None = None,
) -> _T:
    # A crafted document can grow a parser's memory until the pod is OOM-killed (pdfminer decodes PDF streams with no
    # size limit, and a .docx is a zip). The child is capped and gets what is left of the caller's parse budget.
    if memory_limit_bytes is None:
        from skyvern.config import settings  # noqa: PLC0415

        memory_limit_bytes = settings.PDFPLUMBER_MAX_MEMORY_BYTES
    return run_in_capped_subprocess(
        func,
        *args,
        memory_limit_bytes=memory_limit_bytes,
        max_result_bytes=result.max_bytes,
        result_memory_factor=result.memory_factor,
        timeout_seconds=max(
            1.0,
            (FILE_PARSE_STEP_TIMEOUT_SECONDS if budget_seconds is None else budget_seconds)
            - (time.monotonic() - started_at),
        ),
        log_fields={"file_identifier": log_identifier},
        cancel_event=cancel_event,
        env=env,
    )


def _maybe_scanned(page: PageObject, text: str) -> bool:
    if not text.strip():
        return True
    # A scan can carry a line of text, such as the ID that an e-signature service stamps on every page.
    if len(text) >= 100:
        return False
    try:
        return bool(page["/Resources"]["/XObject"])
    except Exception:
        return False


def _join_within_token_limit(page_texts: list[str], max_tokens: int) -> tuple[str, int | None]:
    """Join page texts until the next one would pass max_tokens; also return that page's index, if any."""
    extracted_text = ""
    current_tokens = 0
    for i, page_text in enumerate(page_texts):
        if page_text:
            if max_tokens:
                page_tokens = count_tokens(page_text + "\n")
                if current_tokens + page_tokens > max_tokens:
                    return extracted_text, i
                current_tokens += page_tokens
            extracted_text += page_text + "\n"
    return extracted_text, None


def _scan_form(reader: PdfReader | None, log_identifier: str) -> FormScan:
    if reader is not None:
        try:
            return scan_form(reader)
        except Exception as exc:
            LOG.warning(
                "Could not read the form fields of a PDF",
                file_identifier=log_identifier,
                error_type=type(exc).__name__,
            )
    return FormScan(pages_filled_in=None, stopped=False)


def extract_pdf_file(
    file_path: str,
    file_identifier: str | None = None,
    max_tokens: int = MAX_FILE_PARSE_INPUT_TOKENS,
    stats: PdfExtractStats | None = None,
    memory_limit_bytes: int | None = None,
) -> str:
    """
    Extract text from a PDF file with fallback support.

    This function attempts to parse the PDF using pypdf first. If that fails,
    it automatically falls back to pdfplumber; a page tree past pypdf's depth limit
    is first read again with pypdf in a capped child. This provides robust handling
    of various PDF formats, including those with corrupted streams or non-standard
    formatting that may cause pypdf to fail.

    Args:
        file_path: Path to the PDF file to parse
        file_identifier: Optional identifier for logging (e.g., URL or filename).
                        If not provided, uses file_path.
        stats: Optional out-param that receives the total and included page counts and whether a limit cut the text.

    Returns:
        Extracted text from all pages of the PDF

    Raises:
        PDFParsingError: When both pypdf and pdfplumber fail to parse the PDF, or when the PDF
                         exceeds a pypdf size limit that pdfplumber lacks (pdfplumber is not tried then)

    Example:
        >>> text = extract_pdf_file("/path/to/file.pdf", "document.pdf")
        >>> print(f"Extracted {len(text)} characters")
    """
    identifier = file_identifier or file_path
    log_identifier = identifier.partition("?")[0]
    started_at = time.monotonic()
    stats = stats if stats is not None else PdfExtractStats()

    # Try pypdf first
    reader: PdfReader | None = None
    try:
        reader = PdfReader(file_path)
        extracted_text = ""
        current_tokens = 0
        page_count = len(reader.pages)
        stats.page_count = page_count

        for i in range(page_count):
            page = reader.pages[i]
            page_text = page.extract_text() or ""
            if max_tokens:
                page_tokens = count_tokens(page_text + "\n")
                if current_tokens + page_tokens > max_tokens:
                    LOG.warning(
                        "PDF text exceeds token limit, truncating at page boundary",
                        file_identifier=log_identifier,
                        pages_included=i,
                        total_pages=page_count,
                        max_tokens=max_tokens,
                    )
                    stats.pages_included = i
                    stats.truncated = True
                    break
                current_tokens += page_tokens
            extracted_text += page_text + "\n"
            if _maybe_scanned(page, page_text):
                stats.pages_maybe_scanned += 1
                stats.scanned_pages.append(i + 1)
        else:
            stats.pages_included = page_count

        # Sanitize text to remove characters that cannot be stored in PostgreSQL
        extracted_text = sanitize_postgres_text(extracted_text)

        form_scan = _scan_form(reader, log_identifier)
        stats.pages_filled_in = form_scan.pages_filled_in
        LOG.info(
            "Successfully parsed PDF with pypdf",
            file_identifier=log_identifier,
            page_count=page_count,
            pages_filled_in=form_scan.pages_filled_in,
            form_scan_stopped=form_scan.stopped,
            text_length=len(extracted_text),
        )
        return extracted_text

    except Exception as pypdf_error:
        if hit_pypdf_size_limit(pypdf_error):
            raise _size_limit_failure(identifier, pypdf_error) from pypdf_error
        fallbacks = _fallback_parsers(pypdf_error, pypdf_child.page_texts, pdfplumber_child.page_texts)
        # A parser's error text can quote the page, so the log lines name only the type.
        LOG.warning(
            "Failed to parse PDF with pypdf, trying a fallback parser",
            file_identifier=log_identifier,
            fallback=fallbacks[0][0],
            error_type=type(pypdf_error).__name__,
        )

        fallback_errors: dict[str, str] = {}
        stopped_by: Exception | None = None
        for fallback, fallback_page_texts in fallbacks:
            try:
                # Only text averaging over 8 characters a token, such as long runs of one symbol, stops at this limit
                # before the token cap; the second pass then reads on to the most text a result may hold.
                first_char_limit = (
                    min(max_tokens * _CHARS_PER_TOKEN_STOP, _TEXT_CHAR_LIMIT) if max_tokens else _TEXT_CHAR_LIMIT
                )
                page_texts, page_count, read_every_page = _run_parser_child(
                    fallback_page_texts,
                    file_path,
                    first_char_limit,
                    _TEXT_RESULT.max_bytes,
                    result=_TEXT_RESULT,
                    log_identifier=log_identifier,
                    started_at=started_at,
                    memory_limit_bytes=memory_limit_bytes,
                )
                extracted_text, truncated_at_page = _join_within_token_limit(page_texts, max_tokens)
                read_on_failed = False
                if truncated_at_page is None and not read_every_page and first_char_limit < _TEXT_CHAR_LIMIT:
                    try:
                        more_texts, more_page_count, more_read_every_page = _run_parser_child(
                            fallback_page_texts,
                            file_path,
                            _TEXT_CHAR_LIMIT,
                            _TEXT_RESULT.max_bytes,
                            result=_TEXT_RESULT,
                            log_identifier=log_identifier,
                            started_at=started_at,
                            memory_limit_bytes=memory_limit_bytes,
                        )
                    except CappedSubprocessError as read_on_error:
                        # The first pass already holds usable text, so a second pass that fails does not lose it.
                        read_on_failed = True
                        LOG.warning(
                            "Reading the rest of the PDF with a fallback parser failed, keeping the pages already read",
                            fallback=fallback,
                            file_identifier=log_identifier,
                            failure=read_on_error.kind,
                            pages_included=len(page_texts),
                            total_pages=page_count,
                        )
                    else:
                        page_texts, page_count, read_every_page = more_texts, more_page_count, more_read_every_page
                        extracted_text, truncated_at_page = _join_within_token_limit(page_texts, max_tokens)
                stats.page_count = page_count
                stats.pages_included = truncated_at_page if truncated_at_page is not None else len(page_texts)
                stats.truncated = truncated_at_page is not None or not read_every_page
                stats.scanned_pages = [
                    number for number, text in enumerate(page_texts[: stats.pages_included], 1) if not text.strip()
                ]
                stats.pages_maybe_scanned = len(stats.scanned_pages)
                if truncated_at_page is not None:
                    LOG.warning(
                        "PDF text exceeds token limit, truncating at page boundary",
                        file_identifier=log_identifier,
                        pages_included=truncated_at_page,
                        total_pages=page_count,
                        max_tokens=max_tokens,
                    )
                elif not read_every_page and not read_on_failed:
                    LOG.warning(
                        "PDF text exceeds the size limit for a fallback parse, truncating at page boundary",
                        file_identifier=log_identifier,
                        pages_included=len(page_texts),
                        total_pages=page_count,
                        char_limit=_TEXT_CHAR_LIMIT,
                    )

                # Sanitize text to remove characters that cannot be stored in PostgreSQL
                extracted_text = sanitize_postgres_text(extracted_text)

                form_scan = _scan_form(reader, log_identifier)
                stats.pages_filled_in = form_scan.pages_filled_in
                LOG.info(
                    "Successfully parsed PDF with a fallback parser",
                    fallback=fallback,
                    file_identifier=log_identifier,
                    page_count=page_count,
                    pages_filled_in=form_scan.pages_filled_in,
                    form_scan_stopped=form_scan.stopped,
                    text_length=len(extracted_text),
                )
                return extracted_text

            except Exception as fallback_error:
                fallback_errors[fallback] = str(fallback_error)
                if _stops_fallback(fallback, fallback_error):
                    stopped_by = fallback_error
                    break
                if fallback == fallbacks[-1][0]:
                    break
                LOG.warning(
                    "Fallback PDF parser failed, trying the next one",
                    file_identifier=log_identifier,
                    fallback=fallback,
                    error_type=type(fallback_error).__name__,
                )

        pdfplumber_error = _pdfplumber_error_text(fallback_errors)
        LOG.error(
            "Failed to parse PDF with pypdf and its fallback parsers",
            file_identifier=log_identifier,
            error_type=type(pypdf_error).__name__,
            fallbacks=list(fallback_errors),
        )
        parsing_error = PDFParsingError(
            file_identifier=identifier,
            pypdf_error=str(pypdf_error),
            pdfplumber_error=pdfplumber_error,
        )
        if stopped_by is not None:
            raise parsing_error from stopped_by
        raise parsing_error


def extract_docx_file(
    file_path: str,
    file_identifier: str | None = None,
    max_tokens: int = MAX_FILE_PARSE_INPUT_TOKENS,
    memory_limit_bytes: int | None = None,
    stats: PdfExtractStats | None = None,
) -> str:
    """Return a Word .docx file's paragraph and table-row text in document order, cut at max_tokens. Raises
    CappedSubprocessError when the file cannot be parsed or the capped child fails."""
    log_identifier = (file_identifier or file_path).partition("?")[0]
    block_texts, read_every_block = _run_parser_child(
        docx_child.block_texts,
        file_path,
        _TEXT_CHAR_LIMIT,
        _TEXT_RESULT.max_bytes,
        result=_TEXT_RESULT,
        log_identifier=log_identifier,
        started_at=time.monotonic(),
        memory_limit_bytes=memory_limit_bytes,
    )
    extracted_text, truncated_at_block = _join_within_token_limit(block_texts, max_tokens)
    if stats is not None:
        stats.truncated = truncated_at_block is not None or not read_every_block
    if truncated_at_block is not None:
        LOG.warning(
            "DOCX text exceeds token limit, truncating at block boundary",
            file_identifier=log_identifier,
            blocks_included=truncated_at_block,
            blocks_read=len(block_texts),
            max_tokens=max_tokens,
        )
    elif not read_every_block:
        LOG.warning(
            "DOCX text exceeds the size limit for a parse, truncating at block boundary",
            file_identifier=log_identifier,
            blocks_included=len(block_texts),
            char_limit=_TEXT_CHAR_LIMIT,
        )
    return sanitize_postgres_text(extracted_text)


def validate_pdf_file(
    file_path: str,
    file_identifier: str | None = None,
    *,
    memory_limit_bytes: int | None = None,
    stats: PdfExtractStats | None = None,
) -> bool:
    """
    Validate that a file is a readable PDF.

    This function attempts to validate the PDF using pypdf first. If that fails,
    it automatically falls back to pdfplumber validation; a page tree past pypdf's
    depth limit is first counted again with pypdf in a capped child.

    Args:
        file_path: Path to the PDF file to validate
        file_identifier: Optional identifier for logging (e.g., URL or filename).
                        If not provided, uses file_path.

    Returns:
        True if the PDF can be opened and read by at least one parser

    Raises:
        PDFParsingError: When both pypdf and pdfplumber fail to validate the PDF, or when the PDF
                         exceeds a pypdf size limit that pdfplumber lacks (pdfplumber is not tried then)

    Example:
        >>> if validate_pdf_file("/path/to/file.pdf"):
        ...     print("Valid PDF file")
    """
    identifier = file_identifier or file_path
    log_identifier = identifier.partition("?")[0]
    started_at = time.monotonic()

    # Try pypdf first
    try:
        reader = PdfReader(file_path)
        # Just check if we can access pages, don't read content yet
        _ = len(reader.pages)
        LOG.debug(
            "PDF validation successful with pypdf",
            file_identifier=log_identifier,
        )
        if stats is not None:
            stats.pages_filled_in = _scan_form(reader, log_identifier).pages_filled_in
        return True

    except Exception as pypdf_error:
        if hit_pypdf_size_limit(pypdf_error):
            raise _size_limit_failure(identifier, pypdf_error) from pypdf_error
        # pdfminer recurses once per page-tree level, so pdfplumber cannot count the pages of a very deep tree.
        fallbacks = _fallback_parsers(pypdf_error, pypdf_child.page_count, pdfplumber_child.page_count)
        LOG.debug(
            "PDF validation with pypdf failed, trying a fallback parser",
            file_identifier=log_identifier,
            fallback=fallbacks[0][0],
            error=str(pypdf_error),
        )

        fallback_errors: dict[str, str] = {}
        stopped_by = None
        for fallback, fallback_page_count in fallbacks:
            try:
                _run_parser_child(
                    fallback_page_count,
                    file_path,
                    result=_PAGE_COUNT_RESULT,
                    log_identifier=log_identifier,
                    started_at=started_at,
                    memory_limit_bytes=memory_limit_bytes,
                )
            except Exception as fallback_error:
                fallback_errors[fallback] = str(fallback_error)
                if _stops_fallback(fallback, fallback_error):
                    stopped_by = fallback_error
                    break
                continue
            LOG.info(
                "PDF validation: pypdf failed but a fallback parser succeeded",
                file_identifier=log_identifier,
                fallback=fallback,
                pypdf_error=str(pypdf_error),
            )
            return True

        pdfplumber_error = _pdfplumber_error_text(fallback_errors)
        LOG.error(
            "PDF validation failed with pypdf and its fallback parsers",
            file_identifier=log_identifier,
            pypdf_error=str(pypdf_error),
            fallback_errors=fallback_errors,
        )
        parsing_error = PDFParsingError(
            file_identifier=identifier,
            pypdf_error=str(pypdf_error),
            pdfplumber_error=pdfplumber_error,
        )
        if stopped_by is not None:
            raise parsing_error from stopped_by
        raise parsing_error


def _render_pdf_pages(
    file_path: str,
    log_identifier: str,
    max_pages: int | None,
    resolution: int,
    *,
    for_model: bool,
    timeout_seconds: float = FILE_PARSE_STEP_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    max_result_bytes: int | None = None,
    first_page: int = 1,
) -> RenderedPages:
    if max_result_bytes is None:
        from skyvern.config import settings  # noqa: PLC0415

        max_result_bytes = settings.PDFPLUMBER_MAX_RESULT_BYTES
    pictures, grids, total_pages = _run_parser_child(
        pdfplumber_child.page_images,
        file_path,
        max_pages,
        resolution,
        max_result_bytes,
        for_model,
        first_page,
        result=_ResultLimit(max_result_bytes, _PAGE_IMAGES_MEMORY_FACTOR),
        log_identifier=log_identifier,
        started_at=time.monotonic(),
        budget_seconds=timeout_seconds,
        memory_limit_bytes=memory_limit_bytes,
        env=credential_free_env(),
    )
    if first_page - 1 + len(grids) < total_pages:
        LOG.warning(
            "PDF has more pages than max_pages for image rendering, truncating",
            file_identifier=log_identifier,
            total_pages=total_pages,
            max_pages=max_pages,
        )

    LOG.info(
        "Rendered PDF pages as images for vision-LLM fallback",
        file_identifier=log_identifier,
        pages_rendered=len(grids),
    )
    return RenderedPages(pictures, grids, total_pages)


def render_pdf_pages_as_images(
    file_path: str,
    file_identifier: str | None = None,
    max_pages: int | None = MAX_PDF_OCR_PAGES,
    resolution: int = 150,
) -> list[bytes]:
    """Return one PNG per page at the requested resolution. Pass max_pages=None to render every page."""
    log_identifier = (file_identifier or file_path).partition("?")[0]
    return _render_pdf_pages(file_path, log_identifier, max_pages, resolution, for_model=False).pictures


def render_pdf_pages_for_viewer(
    file_path: str, first_page: int, count: int, file_id: str, cancel_event: threading.Event
) -> tuple[list[pdfplumber_child.PagePicture], int]:
    """Return the pictures of up to count pages, starting at first_page, and the document's page count."""
    return _run_parser_child(
        pdfplumber_child.pages_as_pictures,
        file_path,
        first_page,
        count,
        _VIEWER_LONG_EDGE_PIXELS,
        result=_VIEWER_PAGES_RESULT,
        log_identifier=file_id,
        started_at=time.monotonic(),
        budget_seconds=_VIEWER_BUDGET_SECONDS,
        cancel_event=cancel_event,
        env=credential_free_env(),
    )


def render_pdf_pages_for_model(
    file_path: str,
    file_identifier: str | None = None,
    max_pages: int | None = MAX_PDF_OCR_PAGES,
    timeout_seconds: float = FILE_PARSE_STEP_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    max_result_bytes: int | None = None,
    first_page: int = 1,
) -> RenderedPages:
    log_identifier = (file_identifier or file_path).partition("?")[0]
    render = partial(
        _render_pdf_pages,
        file_path,
        log_identifier,
        max_pages,
        for_model=True,
        memory_limit_bytes=memory_limit_bytes,
        max_result_bytes=max_result_bytes,
        first_page=first_page,
    )
    started_at = time.monotonic()
    try:
        return render(PDF_OCR_RENDER_RESOLUTION, timeout_seconds=timeout_seconds)
    except CappedSubprocessError as exc:
        remaining = timeout_seconds - (time.monotonic() - started_at)
        # A timeout used the budget. After no_headroom, a lower resolution would reserve the same memory.
        if exc.kind in {"timeout", "no_headroom"} or remaining <= 0:
            raise
        LOG.warning(
            "PDF pages could not be rendered for OCR at the higher resolution, rendering them at the lower one",
            file_identifier=log_identifier,
            failure_kind=exc.kind,
            resolution=PDF_OCR_RENDER_RESOLUTION,
            fallback_resolution=PDF_OCR_FALLBACK_RENDER_RESOLUTION,
            remaining_seconds=round(remaining, 1),
        )
    return render(PDF_OCR_FALLBACK_RENDER_RESOLUTION, timeout_seconds=remaining)


def pages_not_read_note(
    total_pages: int,
    *,
    failed: Collection[int] = (),
    read_in_part: Collection[int] = (),
    first_page_over_token_limit: int | None = None,
    pages_rendered: int | None = None,
) -> str | None:
    sentences = []
    for pages, reason in ((failed, "could not be read."), (read_in_part, "could only be read in part.")):
        if pages:
            label = "Page" if len(pages) == 1 else "Pages"
            sentences.append(f"{label} {', '.join(map(str, pages))} {reason}")
    last = total_pages if pages_rendered is None else pages_rendered
    if first_page_over_token_limit is not None:
        first = first_page_over_token_limit
        label = f"Page {first}" if first == last else f"Pages {first} to {last}"
        sentences.append(f"{label} did not fit: the text is longer than this step can return.")
    if last < total_pages:
        label = f"Page {total_pages}" if last + 1 == total_pages else f"Pages {last + 1} to {total_pages}"
        sentences.append(f"{label} could not be read: this step reads only the first {last} pages of a scanned PDF.")
    if not sentences:
        return None
    return f"This file has {total_pages} {'page' if total_pages == 1 else 'pages'}. " + " ".join(sentences)


def extract_upright_pdf_words(file_path: str, page_indexes: Collection[int]) -> dict[int, list[dict[str, Any]]]:
    """Map each requested 0-based page index to pdfplumber's upright words on that page."""
    return _run_parser_child(
        pdfplumber_child.upright_words,
        file_path,
        sorted(page_indexes),
        result=_UPRIGHT_WORDS_RESULT,
        log_identifier=file_path,
        started_at=time.monotonic(),
    )
