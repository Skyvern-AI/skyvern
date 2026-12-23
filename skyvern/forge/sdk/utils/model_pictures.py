import io
import math
from pathlib import Path

from PIL import Image, ImageOps
from PIL.TiffImagePlugin import RESOLUTION_UNIT, TiffImageFile

from skyvern.constants import MAX_IMAGE_BLOCKS, MAX_TOTAL_DECODED_IMAGE_PIXELS

# Anthropic documents 5 MB base64 per image on Bedrock (about 3.75 MB raw) and 8,000 px per side
# (platform.claude.com/docs/en/build-with-claude/vision, "Request limits"). These keep a margin under both.
MAX_PICTURE_BYTES = 3_500_000
MAX_PICTURE_EDGE_PX = 7_900
# Bedrock refuses a request over 20 MB, and base64 adds a third.
MAX_REQUEST_PICTURE_BYTES = 14_000_000
# OpenAI rejects images over 30,000 32 px patches (gpt-6 and gpt-5.6 at default detail), even A0 or ARCH E at
# 150 dpi. Rendering at 29,000 patches' worth of pixels leaves room for partial patches along the edges.
MAX_PICTURE_PIXELS = 29_000 * 32 * 32

# The model scales its input to a maximum edge length and a budget of 4,784 patches of 28 by 28 pixels.
_VIEW_EDGE = 2_576
_VIEW_PIXELS = 4_784 * 28 * 28
# Dense sheets need 150 dpi for small lettering, but ordinary pages read well down to 120 dpi.
_WANTED_DPI = 150
_WHOLE_PAGE_FRACTION = 0.8
# About eleven letters at 1/8 inch fit across a seam.
_OVERLAP_INCHES = 1.25
# Bound the number of model calls for a single sheet.
_MAX_PARTS = 16
# Quality 85 keeps fine print legible at the model's view size. Only noise needs 50 to stay under the byte limit.
_JPEG_QUALITIES = 85, 50
# Without a physical size, treat the short side as the width of a letter page.
_SHORT_SIDE_INCHES = 8.5
# Screens and phones often report 72 to 144 dpi. Scanners typically start at 150.
_MIN_FILE_DPI = 150


def _view_scale(width: float, height: float) -> float:
    return min(1.0, _VIEW_EDGE / max(width, height), math.sqrt(_VIEW_PIXELS / (width * height)))


def _grid(width: int, height: int, dpi: float) -> tuple[int, int]:
    overlap = _OVERLAP_INCHES * dpi

    def seen_dpi(rows: int, columns: int) -> float:
        return dpi * _view_scale((width + (columns - 1) * overlap) / columns, (height + (rows - 1) * overlap) / rows)

    wanted = min(_WANTED_DPI, dpi)
    if seen_dpi(1, 1) >= _WHOLE_PAGE_FRACTION * wanted:
        return 1, 1
    grids = ((r, c) for r in range(1, _MAX_PARTS + 1) for c in range(1, _MAX_PARTS // r + 1))
    return max(grids, key=lambda g: (round(min(seen_dpi(*g), wanted), 3), -g[0] * g[1], seen_dpi(*g)))


def _model_jpeg(image: Image.Image) -> bytes:
    if image.has_transparency_data:
        rgba = image if image.mode == "RGBA" else image.convert("RGBA")
        image = Image.new("RGB", rgba.size, "white")
        image.paste(rgba, mask=rgba.getchannel("A"))
    elif image.mode != "RGB":
        # Pillow otherwise forces nearest-neighbor scaling for bilevel and palette images.
        image = image.convert("RGB")
    scale = _view_scale(*image.size)
    if scale < 1:
        size = max(1, int(image.width * scale)), max(1, int(image.height * scale))
        image = image.resize(size, Image.Resampling.LANCZOS)
    for quality in _JPEG_QUALITIES:
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= MAX_PICTURE_BYTES:
            break
    return buf.getvalue()


def page_pictures(image: Image.Image, dpi: float | None) -> tuple[list[bytes], tuple[int, int]]:
    width, height = image.size
    if dpi is None:
        dpi = min(image.size) / _SHORT_SIDE_INCHES
    rows, columns = _grid(width, height, dpi)
    if (rows, columns) == (1, 1):
        if max(image.size) <= MAX_PICTURE_EDGE_PX and width * height <= MAX_PICTURE_PIXELS:
            mode = "RGBA" if image.has_transparency_data else "RGB"
            if image.mode != mode:
                image = image.convert(mode)
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            if buf.tell() <= MAX_PICTURE_BYTES:
                return [buf.getvalue()], (1, 1)
        return [_model_jpeg(image)], (1, 1)

    overlap = _OVERLAP_INCHES * dpi
    part_width = (width + (columns - 1) * overlap) / columns
    part_height = (height + (rows - 1) * overlap) / rows
    pictures = []
    for row in range(rows):
        y = row * (part_height - overlap)
        for column in range(columns):
            x = column * (part_width - overlap)
            box = round(x), round(y), min(width, round(x + part_width)), min(height, round(y + part_height))
            pictures.append(_model_jpeg(image.crop(box)))
    return pictures, (rows, columns)


def parts_to_read_again(texts: list[str | BaseException], columns: int) -> list[int]:
    """Neighbours overlap by about a tenth. Sharing fewer than one word in 40, rounded down, means one ended early."""
    if len(texts) < 2:
        return []
    words = [{w for w in text.split() if len(w) > 3} if isinstance(text, str) else None for text in texts]
    retry: set[int] = set()
    for i, part in enumerate(words):
        neighbours = [i - columns] if i >= columns else []
        if i % columns:
            neighbours.append(i - 1)
        for j in neighbours:
            other = words[j]
            if part is None or other is None or len(part) == len(other):
                continue
            if len(part & other) < max(len(part), len(other)) // 40:
                retry.add(i if len(part) < len(other) else j)
    return sorted(retry)


def _file_dpi(image: Image.Image) -> float:
    try:
        dpi = float(min(image.info["dpi"]))
    except (KeyError, TypeError, ValueError):
        dpi = 0.0
    # Pillow keeps another frame's dpi when a TIFF frame gives its resolution without a unit.
    if isinstance(image, TiffImageFile) and image.tag_v2.get(RESOLUTION_UNIT) == 1:
        dpi = 0.0
    return dpi if dpi >= _MIN_FILE_DPI else min(image.size) / _SHORT_SIDE_INCHES


def image_file_pictures(path: str | Path, *, reencode: bool = False) -> tuple[list[bytes], list[tuple[int, int]]]:
    path = Path(path)
    pictures: list[bytes] = []
    grids: list[tuple[int, int]] = []
    total_pixels = 0
    pixel_error = f"Image decodes to more than {MAX_TOTAL_DECODED_IMAGE_PIXELS} pixels across frames"
    try:
        with Image.open(path) as image:
            frame_count = getattr(image, "n_frames", 1) if image.format == "TIFF" else 1
            if frame_count > MAX_IMAGE_BLOCKS:
                raise ValueError(f"Image has more than {MAX_IMAGE_BLOCKS} frames")
            if (
                not reencode
                and image.format in {"PNG", "JPEG", "MPO", "WEBP"}
                and max(image.size) <= MAX_PICTURE_EDGE_PX
                and image.width * image.height <= MAX_PICTURE_PIXELS
                and path.stat().st_size <= MAX_PICTURE_BYTES
                and _grid(image.width, image.height, _file_dpi(image)) == (1, 1)
            ):
                return [path.read_bytes()], [(1, 1)]
            if image.format not in {"MPO", "TIFF"} and getattr(image, "n_frames", 1) > 1:
                raise ValueError("Only TIFF images may contain multiple frames")
            for frame_index in range(frame_count):
                image.seek(frame_index)
                dpi = _file_dpi(image)
                whole = _grid(image.width, image.height, dpi) == (1, 1)
                if image.mode.startswith("I") or image.mode == "F":
                    raise ValueError("Image stores more than 8 bits per channel")
                if whole:
                    image.draft("RGB", (_VIEW_EDGE, _VIEW_EDGE))
                total_pixels += image.width * image.height
                if total_pixels > MAX_TOTAL_DECODED_IMAGE_PIXELS:
                    raise ValueError(pixel_error)
                ImageOps.exif_transpose(image, in_place=True)
                frame_pictures, grid = page_pictures(image, dpi)
                pictures.extend(frame_pictures)
                grids.append(grid)
    except Image.DecompressionBombError as exc:
        raise ValueError(pixel_error) from exc
    return pictures, grids
