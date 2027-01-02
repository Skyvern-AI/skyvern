from __future__ import annotations

import codecs
import contextlib
import csv
import json
import os
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import docx
import filetype
import pandas as pd
from charset_normalizer import from_bytes
from PIL import UnidentifiedImageError

from skyvern.exceptions import PDFParsingError
from skyvern.forge.sdk.utils.capped_subprocess import CappedSubprocessError
from skyvern.forge.sdk.utils.capped_subprocess_child import caused_by_memory_error
from skyvern.forge.sdk.utils.model_pictures import image_file_pictures
from skyvern.forge.sdk.utils.pdf_parser import (
    PdfExtractStats,
    extract_docx_file,
    extract_pdf_file,
    render_pdf_pages_for_model,
    scrambled_text_layer_reason,
    validate_pdf_file,
)
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.utils.token_counter import count_tokens

ParserKind = Literal["text", "json", "images", "files"]
DetectionSource = Literal["explicit", "extension", "magic", "fallback"]

_CSV_SNIFF_LINES = 5
_CSV_BINARY_PREFIX_BYTES = 4096
_CSV_UTF_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)
# Unrestricted, csv.Sniffer picks a letter as the delimiter of a one-column file.
_CSV_DELIMITERS = ",\t;|:"
_MAX_CSV_FIELD_SIZE_BYTES = 10 * 1024 * 1024
_MAX_ZIP_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_ZIP_ENTRIES = 1000
_MAX_ZIP_UNCOMPRESSED_BYTES = 1024**3
_ZIP_JUNK_DIRS = ("__MACOSX",)
_ZIP_JUNK_FILES = (".DS_Store", "Thumbs.db")
_ZIP_EOCD_TAIL_BYTES = 65_557 + 20 + 56
OLE_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# Metadata travels in one gRPC message.
_MAX_SHEET_NAMES_BYTES = 64 * 1024
_MAX_ERROR_CHARS = 64 * 1024
# Stands in the text of a PDF error for the file's address, which the parser doesn't get.
PDF_IDENTIFIER = "this file"

csv.field_size_limit(_MAX_CSV_FIELD_SIZE_BYTES)


class ParserFailure(Exception):
    def __init__(self, message: str, *, code: str = "invalid_file") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ParserLimits:
    max_input_bytes: int
    max_output_bytes: int
    max_tokens: int
    max_pdf_ocr_pages: int
    pdf_memory_bytes: int
    pdf_result_bytes: int
    timeout_seconds: float
    max_table_rows: int
    max_table_cells: int
    max_table_decoded_bytes: int

    @property
    def table(self) -> TableLimits:
        return TableLimits(self.max_table_rows, self.max_table_cells, self.max_table_decoded_bytes)


@dataclass(frozen=True)
class TableLimits:
    max_rows: int
    max_cells: int
    max_decoded_bytes: int


@dataclass(frozen=True)
class ParserPart:
    name: str
    data: bytes | None = None
    path: Path | None = None

    @property
    def size(self) -> int:
        if self.data is not None:
            return len(self.data)
        if self.path is None:
            return 0
        return self.path.stat().st_size


@dataclass(frozen=True)
class ParserResult:
    file_type: str
    detection_source: DetectionSource
    kind: ParserKind
    parts: list[ParserPart]
    metadata: dict[str, Any] = field(default_factory=dict)


def _detect_encoding(file_path: Path) -> str:
    with file_path.open("rb") as file:
        raw_data = file.read(65_536)
    # charset-normalizer reports a UTF-8 BOM file as utf_8, which leaves the BOM in the first header.
    if raw_data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    best_match = from_bytes(raw_data).best()
    if best_match and best_match.encoding:
        return best_match.encoding
    for encoding in ("utf-8", "cp1252", "latin-1"):
        try:
            raw_data.decode(encoding)
            return encoding
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _sniff_csv_delimiter(file_path: Path, limits: TableLimits) -> tuple[str, str]:
    check_csv_size_within_limits(file_path, limits)
    with file_path.open("rb") as file:
        raw_prefix = file.read(_CSV_BINARY_PREFIX_BYTES)
    if not raw_prefix.strip():
        raise ParserFailure("File is empty")
    if b"\x00" in raw_prefix and not raw_prefix.startswith(_CSV_UTF_BOMS):
        raise ParserFailure("File contains binary data")

    encoding = _detect_encoding(file_path)
    with file_path.open(encoding=encoding, errors="replace", newline="") as file:
        sample = "".join(line for _, line in zip(range(_CSV_SNIFF_LINES), file, strict=False))
    if not sample.strip():
        raise ParserFailure("File is empty")
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=_CSV_DELIMITERS).delimiter
    except csv.Error:
        delimiter = "\t" if file_path.name.lower().endswith(".tsv") else ","
    return delimiter, encoding


def detect_file_type(file_name: str, file_path: Path, configured_file_type: str) -> tuple[str, DetectionSource]:
    if configured_file_type in {"image", "excel", "pdf", "docx", "zip"}:
        return configured_file_type, "explicit"

    suffix = Path(file_name).suffix.lower()
    extensions = {
        ".xlsx": "excel",
        ".xls": "excel",
        ".xlsm": "excel",
        ".pdf": "pdf",
        ".tsv": "csv",
        ".png": "image",
        ".jpg": "image",
        ".jpeg": "image",
        ".gif": "image",
        ".bmp": "image",
        ".webp": "image",
        ".tiff": "image",
        ".tif": "image",
        ".docx": "docx",
        ".zip": "zip",
        ".csv": "csv",
    }
    if suffix == ".doc":
        raise ParserFailure(
            "Legacy .doc format (Word 97-2003) is not supported. Please convert the file to .docx format."
        )
    if suffix in extensions:
        return extensions[suffix], "extension"

    kind = filetype.guess(str(file_path))
    mime = kind.mime if kind else None
    by_mime = {
        "application/pdf": "pdf",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "excel",
        "application/vnd.ms-excel": "excel",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        "application/zip": "zip",
    }
    if mime in by_mime:
        return by_mime[mime], "magic"
    if mime and mime.startswith("image/"):
        return "image", "magic"
    with file_path.open("rb") as file:
        if file.read(len(OLE_CFB_MAGIC)) == OLE_CFB_MAGIC:
            raise ParserFailure(
                "Legacy .doc format (Word 97-2003) is not supported. Please convert the file to .docx format."
            )
    return "csv", "fallback"


def _clean_dataframe_for_json(dataframe: pd.DataFrame) -> list[dict[str, Any]]:
    cleaned = dataframe.replace({pd.NA: "nan", pd.NaT: "nan"})
    cleaned = cleaned.where(pd.notna(cleaned), "nan")
    records = cleaned.to_dict("records")
    for record in records:
        for key, value in record.items():
            if pd.isna(value):
                record[key] = "nan"
            elif isinstance(value, (pd.Timestamp, datetime, date, time)):
                record[key] = value.isoformat()
            elif isinstance(value, pd.Timedelta):
                record[key] = str(value)
    return records


PARSE_RESOURCE_LIMIT_MESSAGE = (
    "The file is too large or complex to parse within the parser's memory and time limits. "
    "Split it into smaller files, then try again."
)


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", errors="surrogatepass"))


def _json_size_upper_bound(value: object) -> int:
    # JSON escaping turns one character into at most 6 bytes (a \u00XX escape).
    if isinstance(value, dict) and None not in value and None not in value.values():
        try:
            # A CSV record of only string keys and values: count its characters without a Python loop.
            return 6 * (sum(map(len, value)) + sum(map(len, value.values()))) + 7 * len(value) + 2
        except TypeError:
            pass
    if isinstance(value, dict):
        return 2 + sum(7 + 6 * len(key or "null") + _json_size_upper_bound(item) for key, item in value.items())
    if isinstance(value, list):
        return 2 + sum(1 + _json_size_upper_bound(item) for item in value)
    return 6 * len(value) + 2 if isinstance(value, str) else 5


def _encoded_size_within(value: object, budget: int) -> int:
    """Size of value as the parser's compact JSON (escapes included), stopping once it passes budget."""
    # A record that surely fits is sized in one C-encoder call; one that might not is sized field by field, so an
    # oversized record is never built whole just to be measured.
    if _json_size_upper_bound(value) <= budget:
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8", errors="surrogatepass"))
    if isinstance(value, dict):
        size = 2 + max(len(value) - 1, 0)
        for key, item in value.items():
            size += (6 if key is None else _json_size(key)) + 1 + _encoded_size_within(item, budget - size)
            if size > budget:
                break
        return size
    if isinstance(value, list):
        size = 2 + max(len(value) - 1, 0)
        for item in value:
            size += _encoded_size_within(item, budget - size)
            if size > budget:
                break
        return size
    return _json_size(value)


def _check_table_limit(file_kind: str, used: int, limit: int, unit: str) -> None:
    if used > limit:
        raise ParserFailure(
            f"The {file_kind} file exceeds the parse limit of {limit:,} {unit}. "
            "Split it into smaller files or remove unused rows and columns, then try again.",
            code="parse_limit_exceeded",
        )


def check_csv_size_within_limits(file_path: Path, limits: TableLimits) -> None:
    # Decoding never yields more characters than the file has bytes.
    _check_table_limit("CSV", file_path.stat().st_size, limits.max_decoded_bytes, "bytes")


def read_csv_rows_within_limits(reader: csv.DictReader[str], limits: TableLimits) -> list[dict[str, Any]]:
    # Duplicate header names collapse into one dict key, so fields are counted from the header width.
    width = len(reader.fieldnames or ())
    rows: list[dict[str, Any]] = []
    cells = 0
    # Each record is measured as the JSON object the parser emits: every record repeats the header names, and extra
    # fields sit under a None key that serializes as "null". The 2 is the array's brackets.
    output_bytes = 2
    for row in reader:
        overflow = row.get(None)
        cells += width + (len(overflow) if isinstance(overflow, list) else 0)
        # The row and cell limits come first, so an over-wide row is rejected before it is encoded.
        _check_table_limit("CSV", len(rows) + 1, limits.max_rows, "rows")
        _check_table_limit("CSV", cells, limits.max_cells, "cells")
        output_bytes += _encoded_size_within(row, limits.max_decoded_bytes - output_bytes) + (1 if rows else 0)
        _check_table_limit("CSV", output_bytes, limits.max_decoded_bytes, "bytes")
        rows.append(row)
    return rows


def check_workbook_within_limits(file_path: Path, limits: TableLimits) -> None:
    # A zipped workbook (.xlsx, .xlsm, .xlsb, .ods) decodes to its members' total size; .xls is stored uncompressed.
    if zipfile.is_zipfile(file_path):
        try:
            with zipfile.ZipFile(file_path) as archive:
                decoded_bytes = sum(info.file_size for info in archive.infolist())
        except zipfile.BadZipFile as exc:
            raise ParserFailure(f"Invalid Excel file format: {exc}") from exc
    else:
        decoded_bytes = file_path.stat().st_size
    _check_table_limit("Excel", decoded_bytes, limits.max_decoded_bytes, "bytes")


def _parse_csv(file_path: Path, limits: TableLimits) -> list[dict[str, Any]]:
    delimiter, encoding = _sniff_csv_delimiter(file_path, limits)
    with file_path.open(encoding=encoding, errors="replace", newline="") as file:
        return read_csv_rows_within_limits(csv.DictReader(file, delimiter=delimiter), limits)


def _read_sheet(
    file_path: Path, worksheet: str | None, limits: TableLimits, **options: Any
) -> tuple[pd.DataFrame, list[str]]:
    check_workbook_within_limits(file_path, limits)
    if worksheet:
        with pd.ExcelFile(file_path, engine="calamine") as workbook:
            if worksheet not in workbook.sheet_names:
                raise ParserFailure(
                    f'Worksheet "{worksheet}" was not found in the Excel file.', code="worksheet_not_found"
                )
    try:
        with pd.ExcelFile(file_path, engine="calamine") as workbook:
            sheet_names = [str(name) for name in workbook.sheet_names]
            dataframe = pd.read_excel(workbook, sheet_name=worksheet or 0, keep_default_na=False, **options)
    except ParserFailure:
        raise
    except Exception as exc:
        raise ParserFailure(f"Failed to parse Excel file: {exc}") from exc
    # pandas builds the frame from A1 to the last cell holding a value, so its shape is the sheet's full extent.
    rows, columns = dataframe.shape
    _check_table_limit("Excel", rows, limits.max_rows, "rows")
    _check_table_limit("Excel", (rows + 1) * columns, limits.max_cells, "cells")
    return dataframe, sheet_names


def _parse_excel(file_path: Path, worksheet: str | None, limits: TableLimits) -> list[dict[str, Any]]:
    dataframe, _ = _read_sheet(file_path, worksheet, limits)
    return _clean_dataframe_for_json(dataframe.replace("", pd.NA))


def _excel_csv(file_path: Path, worksheet: str | None, limits: TableLimits) -> tuple[bytes, dict[str, Any]]:
    """The sheet as CSV text with every cell as it is stored: the first row is a row, and "00123" stays as it is."""
    dataframe, sheet_names = _read_sheet(file_path, worksheet, limits, header=None, dtype=object)
    data = dataframe.to_csv(header=False, index=False, lineterminator="\n").encode()
    _check_table_limit("Excel", len(data), limits.max_decoded_bytes, "bytes")
    metadata: dict[str, Any] = {"rows": len(dataframe)}
    if _encoded_size_within(sheet_names, _MAX_SHEET_NAMES_BYTES) <= _MAX_SHEET_NAMES_BYTES:
        metadata["sheet_names"] = sheet_names
    return data, metadata


def _rebuilt_value_size(value: object) -> int:
    # json.loads reuses CPython's small ints and the True/False/None singletons, so they add no object per cell.
    if value is None or isinstance(value, bool) or (isinstance(value, int) and -5 <= value <= 256):
        return 0
    return sys.getsizeof(value)


def _excel_json(file_path: Path, worksheet: str | None, limits: TableLimits) -> bytes:
    rows = _parse_excel(file_path, worksheet, limits)
    # The worker rebuilds these rows from the JSON, and short cells take far more memory as objects than as JSON.
    decoded = sum(sys.getsizeof(row) + sum(_rebuilt_value_size(value) for value in row.values()) for row in rows)
    _check_table_limit("Excel", decoded, limits.max_decoded_bytes, "bytes")
    data = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()
    # Cells sharing one stored string each carry their own copy here, so the output can outgrow the file.
    _check_table_limit("Excel", len(data), limits.max_decoded_bytes, "bytes")
    return data


def validate_excel_plain(file_path: str, worksheet: str | None, limits: dict[str, int]) -> dict[str, Any]:
    """Capped-subprocess entry: check the limits that need no parse, then read one row of the sheet to be parsed."""
    try:
        check_workbook_within_limits(Path(file_path), TableLimits(**limits))
        with pd.ExcelFile(file_path, engine="calamine") as workbook:
            # A missing worksheet is reported by the parse step, which names only the requested sheet.
            if worksheet and worksheet not in workbook.sheet_names:
                return {}
            pd.read_excel(workbook, sheet_name=worksheet or 0, nrows=1)
    except ParserFailure as exc:
        return {"error_code": exc.code, "error_message": str(exc)}
    except Exception as exc:
        return {"error_code": "invalid_file", "error_message": str(exc)}
    return {}


def parse_excel_plain(file_path: str, worksheet: str | None, limits: dict[str, int]) -> dict[str, Any]:
    """Capped-subprocess entry: the parsed rows as JSON bytes, or the failure as plain data."""
    try:
        return {"data": _excel_json(Path(file_path), worksheet, TableLimits(**limits))}
    except ParserFailure as exc:
        return {"error_code": exc.code, "error_message": str(exc)}


def _parse_docx(file_path: Path, max_tokens: int) -> tuple[str, bool, int]:
    try:
        document = docx.Document(file_path)
        text_parts: list[str] = []
        current_tokens = 0
        truncated = False
        for paragraph in document.paragraphs:
            if not paragraph.text.strip():
                continue
            paragraph_tokens = count_tokens(paragraph.text)
            if max_tokens and current_tokens + paragraph_tokens > max_tokens:
                truncated = True
                break
            text_parts.append(paragraph.text)
            current_tokens += paragraph_tokens
        if not truncated:
            for table in document.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                    if not row_text:
                        continue
                    row_tokens = count_tokens(row_text)
                    if max_tokens and current_tokens + row_tokens > max_tokens:
                        truncated = True
                        break
                    text_parts.append(row_text)
                    current_tokens += row_tokens
                if truncated:
                    break
        return sanitize_postgres_text("\n".join(text_parts)), truncated, current_tokens
    except ParserFailure:
        raise
    except Exception as exc:
        raise ParserFailure(f"Failed to parse DOCX file: {exc}") from exc


def _parse_pdf(
    file_path: Path, force_ocr: bool, limits: ParserLimits, first_page: int = 1
) -> tuple[ParserKind, list[ParserPart], dict[str, Any]]:
    stats = PdfExtractStats()
    extracted_text = ""
    ocr_reason: str | None = "configured" if force_ocr else None
    if not force_ocr:
        extracted_text = extract_pdf_file(
            str(file_path),
            file_identifier=PDF_IDENTIFIER,
            max_tokens=limits.max_tokens,
            stats=stats,
            memory_limit_bytes=limits.pdf_memory_bytes,
        )
        if not extracted_text.strip():
            ocr_reason = "token_limit" if stats.truncated else "empty"
        else:
            ocr_reason = scrambled_text_layer_reason(extracted_text)
    else:
        validate_pdf_file(
            str(file_path),
            file_identifier=PDF_IDENTIFIER,
            memory_limit_bytes=limits.pdf_memory_bytes,
            stats=stats,
        )

    if ocr_reason is not None:
        rendered = render_pdf_pages_for_model(
            str(file_path),
            file_identifier=PDF_IDENTIFIER,
            max_pages=limits.max_pdf_ocr_pages,
            timeout_seconds=limits.timeout_seconds,
            memory_limit_bytes=limits.pdf_memory_bytes,
            max_result_bytes=limits.pdf_result_bytes,
            first_page=first_page,
        )
        if rendered.pictures or first_page > 1:
            return (
                "images",
                [ParserPart(f"page-{index}", data=image) for index, image in enumerate(rendered.pictures, 1)],
                {
                    "ocr_reason": ocr_reason,
                    "total_pages": rendered.total_pages,
                    "page_grids": [list(grid) for grid in rendered.grids],
                    "first_page": first_page,
                    "pages_filled_in": stats.pages_filled_in,
                },
            )
    return (
        "text",
        [ParserPart("content.txt", data=extracted_text.encode())],
        {
            "truncated": stats.truncated,
            "total_pages": stats.page_count,
            "pages_included": stats.pages_included,
            "pages_maybe_scanned": stats.pages_maybe_scanned,
            "scanned_pages": stats.scanned_pages,
            "pages_filled_in": stats.pages_filled_in,
        },
    )


def _check_image_type(file_path: Path) -> str:
    mime = filetype.guess_mime(str(file_path)) or ""
    if not mime.startswith("image/"):
        raise ParserFailure("File is not a valid image")
    return mime


def _normalize_image(file_path: Path) -> tuple[list[bytes], list[tuple[int, int]]]:
    mime = _check_image_type(file_path)
    try:
        return image_file_pictures(file_path, reencode=True)
    except UnidentifiedImageError as exc:
        raise ParserFailure(
            f"This {mime} image could not be decoded to send to the model", code="undecodable_image"
        ) from exc
    except Exception as exc:
        code = "parse_failed"
        with contextlib.suppress(Exception):
            # A picture that fits the model is returned undecoded here, and the File Parser block sends it like that.
            image_file_pictures(file_path)
            code = "undecodable_image"
        raise ParserFailure(str(exc), code=code) from exc


def _is_zip_junk_member(member_name: str) -> bool:
    parts = PurePosixPath(member_name).parts
    return (
        not parts
        or any(part in _ZIP_JUNK_DIRS for part in parts)
        or parts[-1] in _ZIP_JUNK_FILES
        or parts[-1].startswith("._")
    )


def _read_zip_entry_count(file_path: Path) -> int | None:
    try:
        tail_size = min(file_path.stat().st_size, _ZIP_EOCD_TAIL_BYTES)
        with file_path.open("rb") as file:
            file.seek(-tail_size, os.SEEK_END)
            tail = file.read(tail_size)
        eocd_index = tail.rfind(b"PK\x05\x06")
        if eocd_index < 0 or eocd_index + 22 > len(tail):
            return None
        count = int.from_bytes(tail[eocd_index + 10 : eocd_index + 12], "little")
        if count != 0xFFFF:
            return count
        zip64_index = tail.rfind(b"PK\x06\x06")
        return None if zip64_index < 0 else int.from_bytes(tail[zip64_index + 32 : zip64_index + 40], "little")
    except (OSError, ValueError):
        return None


def _extract_zip(file_path: Path, scratch_dir: Path, max_output_bytes: int) -> list[ParserPart]:
    archive_size = file_path.stat().st_size
    if archive_size > _MAX_ZIP_ARCHIVE_BYTES:
        raise ParserFailure(
            f"ZIP archive size ({archive_size} bytes) exceeds the limit of {_MAX_ZIP_ARCHIVE_BYTES} bytes"
        )
    declared_entries = _read_zip_entry_count(file_path)
    if declared_entries is not None and declared_entries > _MAX_ZIP_ENTRIES:
        raise ParserFailure(
            f"ZIP archive declares {declared_entries} entries, exceeding the limit of {_MAX_ZIP_ENTRIES}"
        )

    extract_dir = scratch_dir / "extracted"
    extract_dir.mkdir()
    with zipfile.ZipFile(file_path) as archive:
        members = [
            member for member in archive.infolist() if not member.is_dir() and not _is_zip_junk_member(member.filename)
        ]
        if len(members) > _MAX_ZIP_ENTRIES:
            raise ParserFailure(f"ZIP archive contains {len(members)} files, exceeding the limit of {_MAX_ZIP_ENTRIES}")
        declared_size = sum(member.file_size for member in members)
        if declared_size > _MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ParserFailure(
                f"ZIP archive uncompressed size ({declared_size} bytes) exceeds the limit of {_MAX_ZIP_UNCOMPRESSED_BYTES} bytes"
            )
        if declared_size > max_output_bytes:
            raise ParserFailure(
                f"ZIP archive uncompressed size ({declared_size} bytes) exceeds the limit of {max_output_bytes} bytes",
                code="output_too_large",
            )
        if any(member.flag_bits & 0x1 for member in members):
            raise ParserFailure("Password-protected ZIP archives are not supported")

        measured = 0
        files: dict[Path, ParserPart] = {}
        for member in members:
            if member.file_size > _MAX_ZIP_UNCOMPRESSED_BYTES - measured:
                raise ParserFailure(
                    f"ZIP archive uncompressed content exceeds the limit of {_MAX_ZIP_UNCOMPRESSED_BYTES} bytes"
                )
            extracted = Path(archive.extract(member, path=extract_dir))
            measured += extracted.stat().st_size
            if measured > _MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ParserFailure(
                    f"ZIP archive uncompressed content exceeds the limit of {_MAX_ZIP_UNCOMPRESSED_BYTES} bytes"
                )
            files[extracted] = ParserPart(str(extracted.relative_to(extract_dir)), path=extracted)
    return sorted(files.values(), key=lambda part: part.name)


def parse_file(
    file_path: Path,
    *,
    file_name: str,
    configured_file_type: str,
    worksheet: str | None,
    force_ocr: bool,
    limits: ParserLimits,
    scratch_dir: Path,
    first_page: int = 1,
    as_csv: bool = False,
    in_document_order: bool = False,
) -> ParserResult:
    file_size = file_path.stat().st_size
    if file_size > limits.max_input_bytes:
        raise ParserFailure(
            f"File size ({file_size} bytes) exceeds the parser input limit of {limits.max_input_bytes} bytes",
            code="input_too_large",
        )
    file_type, detection_source = detect_file_type(file_name, file_path, configured_file_type)

    if file_type == "csv":
        data = json.dumps(_parse_csv(file_path, limits.table), separators=(",", ":"), ensure_ascii=False).encode()
        result = ParserResult(file_type, detection_source, "json", [ParserPart("content.json", data=data)])
    elif file_type == "excel":
        if as_csv:
            data, metadata = _excel_csv(file_path, worksheet, limits.table)
            result = ParserResult(file_type, detection_source, "text", [ParserPart("content.csv", data=data)], metadata)
        else:
            data = _excel_json(file_path, worksheet, limits.table)
            result = ParserResult(file_type, detection_source, "json", [ParserPart("content.json", data=data)])
    elif file_type == "pdf":
        kind, parts, metadata = _parse_pdf(file_path, force_ocr, limits, first_page)
        result = ParserResult(file_type, detection_source, kind, parts, metadata)
    elif file_type == "image":
        images, grids = _normalize_image(file_path)
        result = ParserResult(
            file_type,
            detection_source,
            "images",
            [ParserPart(f"page-{index}", data=image) for index, image in enumerate(images, 1)],
            {"total_pages": len(grids), "page_grids": [list(grid) for grid in grids]},
        )
    elif file_type == "docx" and in_document_order:
        stats = PdfExtractStats()
        text = extract_docx_file(str(file_path), max_tokens=0, memory_limit_bytes=limits.pdf_memory_bytes, stats=stats)
        result = ParserResult(
            file_type,
            detection_source,
            "text",
            [ParserPart("content.txt", data=text.encode())],
            {"truncated": stats.truncated},
        )
    elif file_type == "docx":
        text, truncated, tokens = _parse_docx(file_path, limits.max_tokens)
        result = ParserResult(
            file_type,
            detection_source,
            "text",
            [ParserPart("content.txt", data=text.encode())],
            {"truncated": truncated, "tokens_included": tokens},
        )
    elif file_type == "zip":
        result = ParserResult(
            file_type, detection_source, "files", _extract_zip(file_path, scratch_dir, limits.max_output_bytes)
        )
    else:
        raise ParserFailure(f"Unsupported file type: {file_type}", code="unsupported_type")

    output_size = sum(part.size for part in result.parts)
    if output_size > limits.max_output_bytes:
        raise ParserFailure(
            f"Parser output size ({output_size} bytes) exceeds the limit of {limits.max_output_bytes} bytes",
            code="output_too_large",
        )
    return result


def parse_file_plain(
    file_path: str,
    file_name: str,
    configured_file_type: str,
    worksheet: str | None,
    force_ocr: bool,
    limits: dict[str, Any],
    scratch_dir: str,
    first_page: int = 1,
    as_csv: bool = False,
) -> dict[str, Any]:
    """Subprocess boundary: return only inert builtins accepted by the capped-process reader."""
    try:
        result = parse_file(
            Path(file_path),
            file_name=file_name,
            configured_file_type=configured_file_type,
            worksheet=worksheet,
            force_ocr=force_ocr,
            limits=ParserLimits(**limits),
            scratch_dir=Path(scratch_dir),
            first_page=first_page,
            as_csv=as_csv,
        )
    except ParserFailure as exc:
        return {"error_code": exc.code, "error_message": str(exc)}
    return _plain_result(result)


def _plain_result(result: ParserResult) -> dict[str, Any]:
    return {
        "file_type": result.file_type,
        "detection_source": result.detection_source,
        "kind": result.kind,
        "metadata": result.metadata,
        "parts": [
            {
                "name": part.name,
                "data": part.data,
                "path": str(part.path) if part.path is not None else None,
            }
            for part in result.parts
        ],
    }


def parse_file_for_service(
    file_path: str,
    file_name: str,
    configured_file_type: str,
    worksheet: str | None,
    force_ocr: bool,
    limits: dict[str, Any],
    scratch_dir: str,
    first_page: int = 1,
    as_csv: bool = False,
    in_document_order: bool = False,
) -> dict[str, Any]:
    """Subprocess boundary of the parser service. Every failure comes back with its text and with whether the file fails
    the check that the File Parser block makes before it parses a file itself, so the block can give the same reason."""
    path, parser_limits = Path(file_path), ParserLimits(**limits)
    try:
        return _plain_result(
            parse_file(
                path,
                file_name=file_name,
                configured_file_type=configured_file_type,
                worksheet=worksheet,
                force_ocr=force_ocr,
                limits=parser_limits,
                scratch_dir=Path(scratch_dir),
                first_page=first_page,
                as_csv=as_csv,
                in_document_order=in_document_order,
            )
        )
    except Exception as exc:
        if caused_by_memory_error(exc):
            raise
        failure = _as_failure(exc)
    failed_check = False
    if failure.code not in ("no_headroom", "timeout"):
        file_type, _ = detect_file_type(file_name, path, configured_file_type)
        try:
            _check_file(path, file_type, worksheet, parser_limits)
        except ParserFailure as exc:
            # A check without an answer leaves the reason why the parse failed.
            if exc.code not in ("no_headroom", "timeout"):
                failure, failed_check = exc, True
    return {
        "error_code": failure.code,
        "error_message": str(failure)[:_MAX_ERROR_CHARS],
        "failed_check": failed_check,
    }


def _as_failure(exc: Exception) -> ParserFailure:
    """A new exception, so that the traceback of the old one doesn't keep the parsed file in memory."""
    if isinstance(exc, ParserFailure):
        return ParserFailure(str(exc), code=exc.code)
    stopped = exc.__cause__ if isinstance(exc, PDFParsingError) else exc
    if isinstance(stopped, CappedSubprocessError) and stopped.kind in ("no_headroom", "timeout"):
        return ParserFailure(str(exc), code=stopped.kind)
    return ParserFailure(str(exc), code="invalid_file" if isinstance(exc, PDFParsingError) else "parse_failed")


def _check_file(file_path: Path, file_type: str, worksheet: str | None, limits: ParserLimits) -> None:
    """Raise what FileParserBlock.validate_file_type raises for this file."""
    if file_type == "csv":
        _sniff_csv_delimiter(file_path, limits.table)
    elif file_type == "excel":
        failure = validate_excel_plain(str(file_path), worksheet, asdict(limits.table))
        if failure.get("error_code") == "parse_limit_exceeded":
            raise ParserFailure(failure["error_message"], code="parse_limit_exceeded")
        if failure:
            raise ParserFailure(f"Invalid Excel file format: {failure['error_message']}")
    elif file_type == "pdf":
        try:
            validate_pdf_file(
                str(file_path), file_identifier=PDF_IDENTIFIER, memory_limit_bytes=limits.pdf_memory_bytes
            )
        except PDFParsingError as exc:
            raise _as_failure(exc) from exc
    elif file_type == "image":
        _check_image_type(file_path)
    elif file_type == "docx":
        try:
            docx.Document(str(file_path))
        except Exception as exc:
            raise ParserFailure(f"Invalid DOCX file format: {exc}") from exc
    elif file_type == "zip" and not zipfile.is_zipfile(file_path):
        raise ParserFailure("File is not a valid ZIP archive")
