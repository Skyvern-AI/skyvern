"""The rows a Google Sheets action reads or writes, for each of the ways it can reach Google."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, cast

import structlog

from skyvern.schemas.google_sheets import (
    MAX_COLUMN_INDEX,
    build_a1,
    column_index_to_letter,
    column_letters_to_index,
    extract_a1_sheet_prefix,
    leading_column_offset,
    strip_a1_sheet_prefix,
)

LOG = structlog.get_logger()


def disambiguate_header(header: list[str]) -> list[str]:
    """Rename empty/duplicate header cells so dict(zip(header, row)) does not drop columns."""
    counts: dict[str, int] = {}
    reserved = {h.strip() for h in header if h and h.strip()}
    disambiguated: list[str] = []
    for idx, raw in enumerate(header):
        name = raw.strip() if raw else ""
        if not name:
            candidate = f"col_{idx + 1}"
            suffix = 2
            while candidate in reserved:
                candidate = f"col_{idx + 1}_{suffix}"
                suffix += 1
            disambiguated.append(candidate)
            reserved.add(candidate)
            continue
        if counts.get(name, 0) == 0:
            counts[name] = 1
            disambiguated.append(name)
            continue
        counts[name] += 1
        candidate = f"{name}_{counts[name]}"
        while candidate in reserved:
            counts[name] += 1
            candidate = f"{name}_{counts[name]}"
        disambiguated.append(candidate)
        reserved.add(candidate)
    return disambiguated


def _normalized_sheet_title(title: str | None) -> str | None:
    """Sheets resolves a requested tab title leniently and echoes the canonical one back, so titles
    only compare meaningfully once quoting, surrounding space, and case are removed. Only a matched
    pair is unquoted: an apostrophe is legal in a tab title, and `'24 Data` is its own sheet."""
    if not title:
        return None
    stripped = title.strip()
    if len(stripped) > 1 and stripped.startswith("'") and stripped.endswith("'"):
        stripped = stripped[1:-1]
    return stripped.strip().casefold() or None


def _select_sheet_block(sheets: list[dict[str, Any]], title: str | None) -> dict[str, Any] | None:
    """The sheet object for `title`, or None when the snapshot does not carry it. Anchoring off an
    unrelated tab reads as an empty column and produces a row-1 anchor over populated data.

    Titles compare case-insensitively, so two tabs differing only in case resolve to whichever comes
    first in the response."""
    wanted = _normalized_sheet_title(title)
    if wanted is None:
        return sheets[0] if sheets else None
    for candidate in sheets:
        if _normalized_sheet_title((candidate.get("properties") or {}).get("title")) == wanted:
            return candidate
    return None


def _same_sheet_title(left: str | None, right: str | None) -> bool:
    left_title = _normalized_sheet_title(left)
    right_title = _normalized_sheet_title(right)
    if left_title is None or right_title is None:
        return True
    return left_title == right_title


def read_output(
    payload: Mapping[str, Any],
    *,
    spreadsheet_id: str,
    a1: str,
    sheet_name: str | None,
    has_header_row: bool,
    max_header_chars: int | None = None,
) -> dict[str, Any]:
    """What a read hands on, from a spreadsheet resource with the grid data of the range `a1`."""
    sheets = payload.get("sheets") or []
    target_sheet_title = sheet_name or extract_a1_sheet_prefix(a1)
    sheet_block = _select_sheet_block(sheets, target_sheet_title) or (sheets[0] if sheets else {})
    properties = sheet_block.get("properties") or {}
    data_blocks = sheet_block.get("data") or []
    first_data = data_blocks[0] if data_blocks else {}
    row_data = first_data.get("rowData") or []

    cells: list[list[dict[str, Any]]] = []
    values: list[list[Any]] = []
    for row in row_data:
        row_values = row.get("values") or []
        cells.append([dict(cell) for cell in row_values])
        values.append([cell.get("formattedValue", "") for cell in row_values])

    start_row = int(first_data.get("startRow", 0))
    start_column = int(first_data.get("startColumn", 0))
    row_count = len(cells)
    col_count = max((len(r) for r in cells), default=0)
    end_row_exclusive = start_row + row_count
    end_col_exclusive = start_column + col_count

    merges: list[dict[str, int]] = []
    for merge in sheet_block.get("merges") or []:
        m_start_row = int(merge.get("startRowIndex", 0))
        m_end_row = int(merge.get("endRowIndex", 0))
        m_start_col = int(merge.get("startColumnIndex", 0))
        m_end_col = int(merge.get("endColumnIndex", 0))
        # Clip to the intersection so a merge that begins outside the read window
        # does not produce negative offsets when a downstream rich write replays it.
        clipped_start_row = max(m_start_row, start_row)
        clipped_end_row = min(m_end_row, end_row_exclusive)
        clipped_start_col = max(m_start_col, start_column)
        clipped_end_col = min(m_end_col, end_col_exclusive)
        if clipped_start_row >= clipped_end_row or clipped_start_col >= clipped_end_col:
            continue
        merges.append(
            {
                "start_row_index": clipped_start_row - start_row,
                "end_row_index": clipped_end_row - start_row,
                "start_column_index": clipped_start_col - start_column,
                "end_column_index": clipped_end_col - start_column,
            }
        )

    rows: list[dict[str, Any]] | None = None
    if has_header_row and values:
        header = disambiguate_header([str(h) for h in values[0]])
        # Written out, each row repeats the header's texts as its keys.
        if max_header_chars is not None and sum(map(len, header)) * len(values) > max_header_chars:
            raise ValueError(
                "The texts in the first row are too long to name the columns of this many rows. "
                "Read fewer rows, or set has_header_row to false"
            )
        rows = [dict(zip(header, row)) for row in values[1:]]

    sheet_id = properties.get("sheetId")
    return {
        "spreadsheet_id": spreadsheet_id,
        "range": a1,
        "sheet_id": None if sheet_id is None else int(sheet_id),
        "sheet_title": properties.get("title"),
        "start_row": start_row,
        "start_column": start_column,
        "values": values,
        "rows": rows,
        "cells": cells,
        "merges": merges,
    }


def parse_values(values: str) -> Any:
    """The JSON text a write is given, as raw data: `coerce_rows` turns it into rows."""
    if not values:
        return []
    snippet = values[:200]
    try:
        return json.loads(values)
    except (ValueError, json.JSONDecodeError) as e:
        stripped = values.lstrip()
        hint = ""
        if stripped.startswith("{'") or stripped.startswith("[{'") or stripped.startswith("['"):
            hint = (
                " Looks like a Python dict/list repr - wrap your template with | tojson "
                "(e.g. {{ block_1.output | tojson }})."
            )
        raise ValueError(f"{str(e)}.{hint} Rendered values: {snippet!r}") from e


def coerce_rows(
    raw: Any, column_mapping: Mapping[str, str] | None, *, column_offset: int = 0, max_cells: int | None = None
) -> list[list[Any]]:
    """Rows for the write payload, addressed relative to the column the write starts at."""
    if isinstance(raw, dict):
        if isinstance(raw.get("values"), list) and isinstance(raw.get("rows"), list):
            LOG.warning("Google Sheets write payload has both 'values' and 'rows'; using 'values'")
        for key in ("values", "rows"):
            inner = raw.get(key)
            if isinstance(inner, list):
                raw = inner
                break
        else:
            # A bare object (no values/rows wrapper) is a single record; write it as one row.
            raw = [raw]
    if not isinstance(raw, list):
        raise ValueError("Google Sheets write expects a JSON array of rows")
    if not raw:
        return []
    if all(isinstance(row, list) for row in raw):
        rows = cast(list[list[Any]], raw)
        return rows
    if all(isinstance(row, dict) for row in raw):
        if not column_mapping:
            raise ValueError("column_mapping is required when writing a list of objects to Google Sheets")
        indexed: list[tuple[int, str]] = []
        seen_columns: set[int] = set()
        for field_key, target in column_mapping.items():
            target_str = str(target).strip().upper()
            # str.isalpha accepts non-ASCII letters; restrict to A-Z so we never silently
            # map "Ω" or "Α" to a column index.
            if not target_str or not re.fullmatch(r"[A-Z]+", target_str):
                raise ValueError(f"column_mapping target must be a column letter (A, B, ... ZZ), got: {target!r}")
            col_index = column_letters_to_index(target_str)
            if col_index > MAX_COLUMN_INDEX:
                raise ValueError(f"column_mapping target {target!r} exceeds the Google Sheets column limit (ZZZ)")
            if col_index in seen_columns:
                raise ValueError(f"column_mapping has duplicate destination column: {target!r}")
            pos = col_index - column_offset
            if pos < 0:
                raise ValueError(
                    f"column_mapping target {target!r} falls before the range start column; "
                    f"widen the range or remap this field"
                )
            seen_columns.add(col_index)
            indexed.append((pos, field_key))
        available_keys: set[str] = set()
        for row in raw:
            available_keys.update(row.keys())
        if available_keys.isdisjoint(column_mapping.keys()):
            raise ValueError(
                "column_mapping does not match the data: it maps fields "
                f"{sorted(column_mapping.keys())}, but the data rows only contain "
                f"{sorted(available_keys)}. Field names are case-sensitive; check that each "
                "column_mapping key exactly matches a key in your data."
            )
        width = max(pos for pos, _ in indexed) + 1
        if max_cells is not None and width * len(raw) > max_cells:
            raise ValueError(
                f"These rows and columns together make more than {max_cells:,} cells. "
                "Write fewer rows, or use columns closer to the start of the range"
            )
        coerced: list[list[Any]] = []
        for row in raw:
            padded: list[Any] = [None] * width
            for pos, field_key in indexed:
                padded[pos] = row.get(field_key)
            coerced.append(padded)
        return coerced
    raise ValueError("Google Sheets write expects rows to be all lists or all objects")


def destination_columns(sheet_title: str | None, *, column: str, rows: list[list[Any]]) -> str:
    """The whole columns an append fills, for `append_anchor`."""
    # Whole columns, not the configured range, which would truncate the rows we can see. Every
    # column this write fills, not just the pinned one: a mapped row can leave the start column
    # empty on every run, and reading it alone would report row 1 forever.
    width = max((len(row) for row in rows), default=1)
    cells = f"{column}:{column_index_to_letter(column_letters_to_index(column) + max(width, 1) - 1)}"
    return build_a1(sheet_title, cells) or cells


def append_anchor(snapshot: Mapping[str, Any], *, sheet_title: str | None, column: str) -> str | None:
    """The pinned column's first free cell, so an append starts where the block asked rather than
    wherever the API's own table search lands. None when the snapshot cannot answer that."""
    sheet_block = _select_sheet_block(snapshot.get("sheets") or [], sheet_title)
    # A missing data key means the read could not answer; only a present-but-empty one means the
    # column is free. Conflating them anchors at row 1 of a populated sheet.
    if sheet_block is None or "data" not in sheet_block:
        return None
    data_blocks = sheet_block.get("data") or []
    first_data = data_blocks[0] if data_blocks else {}
    row_data = first_data.get("rowData") or []
    last_filled = 0
    for index, row in enumerate(row_data, start=1):
        # A formula rendering "" carries no formattedValue, so an anchor keyed on it alone would
        # overwrite the formula.
        if any(cell.get("formattedValue") or cell.get("userEnteredValue") for cell in (row.get("values") or [])):
            last_filled = index
    next_row = int(first_data.get("startRow", 0)) + last_filled + 1
    # Past the last grid row an anchored A1 is rejected outright, while the unanchored range lets
    # Sheets grow the sheet the way it did before anchoring existed.
    row_count = ((sheet_block.get("properties") or {}).get("gridProperties") or {}).get("rowCount")
    if isinstance(row_count, int | float) and next_row > row_count:
        return None
    return build_a1(sheet_title, f"{column}{next_row}")


def write_output(
    payload: Mapping[str, Any],
    *,
    spreadsheet_id: str,
    write_mode: str,
    a1: str,
    range_sent: str,
    anchor_source: str,
    rows: list[list[Any]],
) -> dict[str, Any]:
    updates = payload.get("updates") or payload
    return {
        "spreadsheet_id": spreadsheet_id,
        "write_mode": write_mode,
        "requested_destination": a1,
        "range_sent": range_sent,
        "updated_range": updates.get("updatedRange"),
        "updated_range_source": "values_api_updated_range",
        "destination_anchor_source": anchor_source,
        "rows_written": int(updates.get("updatedRows", len(rows))),
        "response": payload,
    }


def destination_mismatch(
    *,
    requested_a1: str,
    start_letters: str | None,
    sheet_name: str | None,
    rows: list[list[Any]],
    updated_range: str | None,
    write_mode: str,
) -> str | None:
    """Failure text when the API reports the write reached outside the destination the block asked
    for: a different sheet, a different start column, or more columns than the block sent. The bound
    is one-sided because a report narrower than the rows sent still lands where the block asked, and
    a sheet-only destination names no column to compare at all.

    Rows are laid out relative to the range's start column whether or not column_mapping is used, so
    this holds without a resolved anchor: a report starting elsewhere means the data landed there."""
    if not start_letters or not updated_range:
        return None
    requested_sheet = sheet_name or extract_a1_sheet_prefix(requested_a1)
    if not _same_sheet_title(requested_sheet, extract_a1_sheet_prefix(updated_range)):
        return _mismatch_reason(requested_a1, updated_range, write_mode)
    start_column = column_letters_to_index(start_letters)
    if leading_column_offset(updated_range) != start_column:
        return _mismatch_reason(requested_a1, updated_range, write_mode)
    widest_row = max((len(row) for row in rows), default=1)
    actual_end = strip_a1_sheet_prefix(updated_range).split(":")[-1]
    if leading_column_offset(actual_end) > start_column + max(widest_row, 1) - 1:
        return _mismatch_reason(requested_a1, updated_range, write_mode)
    return None


def _mismatch_reason(requested_a1: str, updated_range: str, write_mode: str) -> str:
    rerun = " so running this again appends them again" if write_mode == "append" else ""
    return (
        f"Google Sheets reported the write landed outside the requested destination: "
        f"requested {requested_a1}, actually updated {updated_range}. The rows were written to that "
        f"range,{rerun or ' and were not rolled back'}."
    )
