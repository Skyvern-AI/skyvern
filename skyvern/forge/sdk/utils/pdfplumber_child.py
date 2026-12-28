"""The child imports only the standard library, PDF libraries, model_pictures and its own bootstrap.
Every call pays for these imports in a fresh interpreter."""

import io
import math
from contextlib import closing, nullcontext
from itertools import islice
from typing import Any

import pdfplumber
import pypdfium2
from pdfplumber.page import Page

from skyvern.forge.sdk.utils.capped_subprocess_child import collect_texts
from skyvern.forge.sdk.utils.model_pictures import MAX_PICTURE_PIXELS, page_pictures


class PageImagesTooLarge(Exception):
    pass


def _page_text(page: Page) -> str:
    text = page.extract_text() or ""
    page.close()
    return text


def page_texts(file_path: str, char_limit: int | None, max_bytes: int) -> tuple[list[str], int, bool]:
    """Return the page texts in order, the page count, and whether every page was read, within collect_texts'
    limits."""
    with pdfplumber.open(file_path) as pdf:
        texts, read_every_page = collect_texts(pdf.pages, _page_text, char_limit, max_bytes)
        return texts, len(pdf.pages), read_every_page


def page_count(file_path: str) -> int:
    with pdfplumber.open(file_path) as pdf:
        return len(pdf.pages)


def _page_resolution(page: Page, resolution: int, max_page_pixels: int | None) -> float:
    area_square_inches = float(page.width) * float(page.height) / (72 * 72)
    if max_page_pixels is None or area_square_inches <= 0:
        return resolution
    return min(resolution, math.sqrt(max_page_pixels / area_square_inches))


def _is_photo(page: pypdfium2.PdfPage) -> bool:
    try:
        objects = list(islice(page.get_objects(max_depth=1), 2))
        if len(objects) != 1 or not isinstance(objects[0], pypdfium2.PdfImage):
            return False
        left, bottom, right, top = objects[0].get_bounds()
        width, height = objects[0].get_px_size()
        area = (right - left) * (top - bottom)
        return area > 0 and math.sqrt(width * height / area) * 72 < 100
    except pypdfium2.PdfiumError:
        return False


def page_images(
    file_path: str, max_pages: int | None, resolution: int, max_total_bytes: int, for_model: bool = False
) -> tuple[list[bytes], list[tuple[int, int]], int]:
    pictures: list[bytes] = []
    grids: list[tuple[int, int]] = []
    total_bytes = 0
    with (
        pdfplumber.open(file_path) as pdf,
        pypdfium2.PdfDocument(file_path) if for_model else nullcontext() as document,
    ):
        total_pages = len(pdf.pages)
        for index, page in enumerate(pdf.pages[:max_pages]):
            dpi = _page_resolution(page, resolution, MAX_PICTURE_PIXELS if for_model else None)
            image = page.to_image(resolution=dpi).original
            page.close()
            if document is not None:
                with closing(document[index]) as pdf_page:
                    photo = _is_photo(pdf_page)
                page_parts, grid = page_pictures(image, None if photo else dpi)
            else:
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                page_parts, grid = [buf.getvalue()], (1, 1)
            total_bytes += sum(map(len, page_parts))
            if total_bytes > max_total_bytes:
                raise PageImagesTooLarge(
                    f"the first {index + 1} rendered pages pass the "
                    f"{max_total_bytes // (1024 * 1024)} MiB limit on page images"
                )
            pictures.extend(page_parts)
            grids.append(grid)
    return pictures, grids, total_pages


def upright_words(file_path: str, page_indexes: list[int]) -> dict[int, list[dict[str, Any]]]:
    wanted = set(page_indexes)
    words_by_page: dict[int, list[dict[str, Any]]] = {}
    with pdfplumber.open(file_path) as pdf:
        for page_index, page in enumerate(pdf.pages):
            if page_index in wanted:
                words = page.extract_words(extra_attrs=["upright"])
                words_by_page[page_index] = [w for w in words if w.get("upright", True)]
            page.close()
    return words_by_page
