"""The child imports only the standard library, PDF libraries, model_pictures and its own bootstrap.
Every call pays for these imports in a fresh interpreter."""

import io
import math
from collections.abc import Callable
from contextlib import closing, nullcontext
from itertools import groupby, islice
from typing import Any

import pdfplumber
import pypdfium2
from pdfplumber.page import Page

from skyvern.forge.sdk.utils.capped_subprocess_child import collect_texts
from skyvern.forge.sdk.utils.model_pictures import MAX_PICTURE_PIXELS, page_pictures

# A word with its left, top, right and bottom in the picture of its page.
PageWord = tuple[str, int, int, int, int]
PagePicture = tuple[int, int, int, bytes, list[PageWord]]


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
    file_path: str,
    max_pages: int | None,
    resolution: int,
    max_total_bytes: int,
    for_model: bool = False,
    first_page: int = 1,
) -> tuple[list[bytes], list[tuple[int, int]], int]:
    pictures: list[bytes] = []
    grids: list[tuple[int, int]] = []
    total_bytes = 0
    with (
        pdfplumber.open(file_path) as pdf,
        pypdfium2.PdfDocument(file_path) if for_model else nullcontext() as document,
    ):
        total_pages = len(pdf.pages)
        last_page = None if max_pages is None else first_page - 1 + max_pages
        for index, page in enumerate(pdf.pages[first_page - 1 : last_page], first_page - 1):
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
                    f"the first {len(grids) + 1} rendered pages pass the "
                    f"{max_total_bytes // (1024 * 1024)} MiB limit on page images"
                )
            pictures.extend(page_parts)
            grids.append(grid)
    return pictures, grids, total_pages


def _words_in_picture(page: pypdfium2.PdfPage, to_picture: Callable[[float, float], tuple[int, int]]) -> list[PageWord]:
    words: list[PageWord] = []
    with closing(page.get_textpage()) as text:
        letters = [chr(pypdfium2.raw.FPDFText_GetUnicode(text, index)) for index in range(text.count_chars())]
        # PDFium gives the hyphen that splits a word at the end of a line as \x02.
        for is_gap, chars in groupby(range(len(letters)), key=lambda i: letters[i].isspace() or letters[i] == "\x02"):
            if is_gap:
                continue
            indexes = list(chars)
            lefts, bottoms, rights, tops = zip(*(text.get_charbox(index) for index in indexes))
            xs, ys = zip(to_picture(min(lefts), max(tops)), to_picture(max(rights), min(bottoms)))
            # A broken font can give half of a surrogate pair, which no JSON can hold.
            word = "".join(letters[index] for index in indexes).encode("utf-16", "surrogatepass")
            words.append((word.decode("utf-16", "ignore"), min(xs), min(ys), max(xs), max(ys)))
    return words


def pages_as_pictures(file_path: str, first_page: int, count: int, long_edge: int) -> tuple[list[PagePicture], int]:
    pictures: list[PagePicture] = []
    with pypdfium2.PdfDocument(file_path) as document:
        document.init_forms()
        total_pages = len(document)
        for index in range(first_page - 1, min(first_page - 1 + count, total_pages)):
            with closing(document[index]) as page:
                scale = long_edge / max(page.get_size())
                with closing(page.render(scale=scale, may_draw_forms=True)) as bitmap, bitmap.to_pil() as image:
                    buffer = io.BytesIO()
                    image.save(buffer, format="WEBP", quality=90)
                    if page.formenv:
                        # Only now the text of the page holds the values of its form fields.
                        page.flatten()
                    with closing(document[index]) as filled_page:
                        words = _words_in_picture(filled_page, bitmap.get_posconv(page).to_bitmap)
                    pictures.append((index + 1, image.width, image.height, buffer.getvalue(), words))
    return pictures, total_pages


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
