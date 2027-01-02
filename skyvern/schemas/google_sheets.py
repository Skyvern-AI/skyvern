import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from skyvern.forge.sdk.integrations.google.client import GoogleAPIError

_SPREADSHEET_URL_RE = re.compile(r"/spreadsheets(?:/u/\d+)?/d/([a-zA-Z0-9-_]+)")
_BARE_ID_RE = re.compile(r"^[a-zA-Z0-9-_]{20,}$")
_A1_CELL_RE = re.compile(r"^([A-Z]+)(\d+)$")
_A1_COLUMN_ONLY_RE = re.compile(r"^([A-Z]+)$")

MAX_COLUMN_INDEX = 18277


class GoogleSheetsAPIError(GoogleAPIError):
    """Raised when the Drive or Sheets API returns a non-2xx response."""


def extract_spreadsheet_id(url_or_id: str) -> str:
    if not url_or_id:
        raise ValueError("Empty spreadsheet reference")
    match = _SPREADSHEET_URL_RE.search(url_or_id)
    if match:
        return match.group(1)
    if _BARE_ID_RE.match(url_or_id):
        return url_or_id
    raise ValueError(f"Could not extract spreadsheet id from: {url_or_id}")


def extract_sheet_gid(url: str) -> int | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    for component in (parts.fragment, parts.query):
        values = parse_qs(component).get("gid")
        if values:
            try:
                return int(values[0])
            except ValueError:
                return None
    return None


def is_plain_cell_range(cell_range: str) -> bool:
    """True for cell or column A1 with no sheet title (``D8``, ``D:D``, ``A2:D5``); a named range is not."""
    parts = cell_range.strip().split(":")
    if len(parts) > 2 or (len(parts) == 1 and not _A1_CELL_RE.match(parts[0])):
        return False
    for part in parts:
        match = _A1_CELL_RE.match(part) or _A1_COLUMN_ONLY_RE.match(part)
        if match is None or column_letters_to_index(match.group(1)) > MAX_COLUMN_INDEX:
            return False
    return True


def quote_sheet_name(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def unquote_sheet_name(name: str) -> str:
    """Only a matched pair is unquoted: an apostrophe is legal in a tab title, and `'24 Data` is its own sheet."""
    name = name.strip()
    return name[1:-1].replace("''", "'") if len(name) > 1 and name[0] == name[-1] == "'" else name


def build_a1(sheet_name: str | None, cell_range: str | None) -> str | None:
    """One A1 destination from a tab name, a range, or both. Raises ValueError when they name different tabs."""
    if sheet_name and cell_range and "!" in cell_range:
        # Cells and named ranges cannot hold a "!", so the last one ends the tab name.
        prefix, cells = cell_range.rsplit("!", 1)
        tab = unquote_sheet_name(prefix)
        # Spaces count: "Leads" and "Leads " can be two tabs.
        if tab and tab.casefold() != sheet_name.casefold():
            raise ValueError(
                f"sheet_name is {sheet_name!r} but range {cell_range!r} reads as being on the tab {tab!r}."
            )
        cell_range = cells
    quoted = quote_sheet_name(sheet_name) if sheet_name else None
    if quoted and cell_range:
        return f"{quoted}!{cell_range}"
    if quoted:
        return quoted
    if cell_range:
        return cell_range
    return None


def column_letters_to_index(letters: str) -> int:
    if len(letters) > 3:
        # Past ZZZ, the last column there is. Converting a very long text would take seconds.
        return MAX_COLUMN_INDEX + 1
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1


def column_index_to_letter(index: int) -> str:
    # 0 -> "A", 25 -> "Z", 26 -> "AA"
    if index < 0:
        raise ValueError(f"column index must be non-negative, got: {index}")
    letters: list[str] = []
    n = index
    while True:
        letters.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(letters))


def build_append_dimension_request(*, sheet_id: int, dimension: str, length: int) -> dict[str, Any]:
    """Build a Sheets batchUpdate appendDimension request adding `length` columns or rows."""
    if dimension not in ("COLUMNS", "ROWS"):
        raise ValueError(f"dimension must be COLUMNS or ROWS, got: {dimension!r}")
    if length <= 0:
        raise ValueError(f"length must be positive, got: {length}")
    return {
        "appendDimension": {
            "sheetId": sheet_id,
            "dimension": dimension,
            "length": length,
        }
    }


def strip_a1_sheet_prefix(a1: str) -> str:
    if a1.startswith("'"):
        idx = 1
        while idx < len(a1):
            if a1[idx] == "'":
                if idx + 1 < len(a1) and a1[idx + 1] == "'":
                    idx += 2
                    continue
                break
            idx += 1
        if idx < len(a1) and idx + 1 < len(a1) and a1[idx + 1] == "!":
            return a1[idx + 2 :]
    if "!" in a1:
        return a1.rsplit("!", 1)[1]
    return a1


def extract_a1_sheet_prefix(a1: str | None) -> str | None:
    """Return the unquoted sheet title from an A1 string (e.g. ``'Target'!B2:C3`` -> ``Target``)."""
    if not a1:
        return None
    if a1.startswith("'"):
        idx = 1
        while idx < len(a1):
            if a1[idx] == "'":
                if idx + 1 < len(a1) and a1[idx + 1] == "'":
                    idx += 2
                    continue
                break
            idx += 1
        if idx < len(a1) and idx + 1 < len(a1) and a1[idx + 1] == "!":
            return a1[1:idx].replace("''", "'") or None
        return None
    if "!" in a1:
        sheet_part = a1.partition("!")[0]
        return sheet_part or None
    return None


def _leading_column_letters(cell_range: str | None) -> str | None:
    """Column letters an A1 body starts at (``C``, ``C:C``, ``C1``, ``C1:E1``), else None."""
    if not cell_range:
        return None
    start = strip_a1_sheet_prefix(cell_range).split(":", 1)[0].strip().upper()
    match = _A1_CELL_RE.match(start) or _A1_COLUMN_ONLY_RE.match(start)
    return match.group(1) if match else None


def leading_column_offset(a1: str | None) -> int:
    return column_letters_to_index(_leading_column_letters(a1) or "A")


def destination_start_column(cell_range: str | None) -> str | None:
    """The pinned start column, or None when the range names no column. Pass the range field rather
    than a composed A1, since a short bare sheet title would otherwise read as column letters."""
    letters = _leading_column_letters(cell_range)
    if letters is None or column_letters_to_index(letters) > MAX_COLUMN_INDEX:
        return None
    return letters


def a1_to_grid_range(a1: str, sheet_id: int) -> dict[str, int]:
    body = strip_a1_sheet_prefix(a1)
    parts = body.split(":")
    if len(parts) == 1:
        parts = [parts[0], parts[0]]
    elif len(parts) != 2:
        raise ValueError(f"Unsupported A1 range: {a1!r}")
    start_match = _A1_CELL_RE.match(parts[0].upper())
    end_match = _A1_CELL_RE.match(parts[1].upper())
    if not start_match or not end_match:
        raise ValueError(f"Only fully qualified A1 ranges are supported, got: {a1!r}")
    start_col = column_letters_to_index(start_match.group(1))
    start_row = int(start_match.group(2)) - 1
    end_col = column_letters_to_index(end_match.group(1))
    end_row = int(end_match.group(2)) - 1
    # A1 rows are 1-based. `_A1_CELL_RE` accepts "A0", which used to come back as
    # startRowIndex=-1: the Sheets API rejects that grid range with a 400, and callers
    # that treat startRowIndex as an origin would shift their merges by one row.
    if start_row < 0 or end_row < 0:
        raise ValueError(f"A1 rows are 1-based, got: {a1!r}")
    return {
        "sheetId": sheet_id,
        "startRowIndex": start_row,
        "endRowIndex": end_row + 1,
        "startColumnIndex": start_col,
        "endColumnIndex": end_col + 1,
    }
