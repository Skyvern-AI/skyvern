from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import structlog

from skyvern.config import settings
from skyvern.forge.sdk.integrations.google import client as google_client
from skyvern.schemas.google_sheets import GoogleSheetsAPIError, extract_spreadsheet_id, quote_sheet_name  # noqa: F401

LOG = structlog.get_logger()

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
MIME_SPREADSHEET = "application/vnd.google-apps.spreadsheet"


async def _send(
    method: str,
    url: str,
    access_token: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    max_attempts: int | None = None,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    response = await google_client.request(
        method,
        url,
        access_token=access_token,
        params=params,
        json=json_body,
        headers=headers,
        max_attempts=max(1, settings.GOOGLE_SHEETS_API_MAX_RETRIES) if max_attempts is None else max_attempts,
        error_class=GoogleSheetsAPIError,
    )
    if not response.is_success:
        raise google_client.error_from_response(
            response, GoogleSheetsAPIError, default_message="Google API error", body_text_when_message_missing=True
        )
    return response.json()


@dataclass(frozen=True)
class SpreadsheetSummary:
    id: str
    name: str
    modified_time: str | None = None
    web_view_link: str | None = None


@dataclass(frozen=True)
class PagedSpreadsheets:
    spreadsheets: list[SpreadsheetSummary] = field(default_factory=list)
    next_page_token: str | None = None
    incomplete_search: bool = False


@dataclass(frozen=True)
class SheetTab:
    sheet_id: int
    title: str
    index: int | None = None


@dataclass(frozen=True)
class CreatedSpreadsheet:
    id: str
    title: str
    web_view_link: str | None = None
    first_sheet_name: str | None = None


@dataclass(frozen=True)
class SheetHeader:
    letter: str
    name: str


@dataclass(frozen=True)
class SheetGridProperties:
    sheet_id: int
    title: str
    column_count: int
    row_count: int
    merges: list[dict[str, int]] | None = None
    merges_complete: bool = False


def _escape_drive_q(value: str) -> str:
    """Escape user input for a Drive v3 q= filter (backslash + single quote)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _build_drive_q(search_query: str | None) -> str:
    terms = [f"mimeType = '{MIME_SPREADSHEET}'", "trashed = false"]
    if search_query:
        terms.append(f"name contains '{_escape_drive_q(search_query)}'")
    return " and ".join(terms)


async def list_spreadsheets(
    access_token: str,
    query: str | None = None,
    page_token: str | None = None,
    page_size: int = 25,
    search_all_drives: bool = False,
) -> PagedSpreadsheets:
    """List spreadsheets via Drive v3 files.list, filtered to Google Sheets MIME."""
    params: dict[str, Any] = {
        "q": _build_drive_q(query),
        "pageSize": max(1, min(100, page_size)),
        "fields": "nextPageToken,files(id,name,modifiedTime,webViewLink)",
        "orderBy": "modifiedTime desc",
        "spaces": "drive",
        # Include spreadsheets that live in shared drives; without these, picker
        # results omit any sheet not owned by the user, which breaks orgs that
        # standardize on shared drives.
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    if search_all_drives:
        # The default corpora=user only returns shared-drive files the user has already opened.
        params["corpora"] = "allDrives"
        params["fields"] = "nextPageToken,incompleteSearch,files(id,name,modifiedTime,webViewLink)"
    if page_token:
        params["pageToken"] = page_token

    payload = await _send("GET", f"{DRIVE_API_BASE}/files", access_token, params=params)
    items = payload.get("files") or []
    return PagedSpreadsheets(
        spreadsheets=[
            SpreadsheetSummary(
                id=item["id"],
                name=item.get("name") or item["id"],
                modified_time=item.get("modifiedTime"),
                web_view_link=item.get("webViewLink"),
            )
            for item in items
            if item.get("id")
        ],
        next_page_token=payload.get("nextPageToken"),
        incomplete_search=search_all_drives and payload.get("incompleteSearch") is True,
    )


async def get_spreadsheet_tabs(access_token: str, spreadsheet_id: str) -> list[SheetTab]:
    """Fetch the tab (sheet) metadata for a spreadsheet via Sheets v4."""
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    params = {"fields": "sheets(properties(sheetId,title,index))"}
    payload = await _send("GET", f"{SHEETS_API_BASE}/{spreadsheet_id}", access_token, params=params)
    tabs: list[SheetTab] = []
    for sheet in payload.get("sheets") or []:
        props = sheet.get("properties") or {}
        sheet_id = props.get("sheetId")
        title = props.get("title")
        if sheet_id is None or title is None:
            continue
        tabs.append(SheetTab(sheet_id=int(sheet_id), title=title, index=props.get("index")))
    return tabs


async def get_spreadsheet_summary(access_token: str, spreadsheet_id: str) -> SpreadsheetSummary:
    """Fetch a single spreadsheet's Drive metadata by id, for block rehydration on reload."""
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    params = {
        "fields": "id,name,modifiedTime,webViewLink",
        # Mirror list_spreadsheets so sheets in shared drives resolve.
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    payload = await _send(
        "GET", f"{DRIVE_API_BASE}/files/{quote(spreadsheet_id, safe='')}", access_token, params=params
    )
    file_id = payload.get("id")
    if not file_id:
        raise GoogleSheetsAPIError(
            status=500,
            code="malformed_response",
            message="Drive response missing file id",
        )
    return SpreadsheetSummary(
        id=file_id,
        name=payload.get("name") or file_id,
        modified_time=payload.get("modifiedTime"),
        web_view_link=payload.get("webViewLink"),
    )


async def create_spreadsheet(access_token: str, title: str) -> CreatedSpreadsheet:
    """Create a new spreadsheet via Sheets v4 spreadsheets.create."""
    body = {"properties": {"title": title or "Untitled spreadsheet"}}
    payload = await _send("POST", SHEETS_API_BASE, access_token, json_body=body, max_attempts=1)
    spreadsheet_id = payload.get("spreadsheetId")
    if not spreadsheet_id:
        raise GoogleSheetsAPIError(
            status=500,
            code="malformed_response",
            message="Sheets API response missing spreadsheetId",
        )
    props = payload.get("properties") or {}
    sheets = payload.get("sheets") or []
    first_sheet_name: str | None = None
    if sheets:
        first_sheet_name = (sheets[0].get("properties") or {}).get("title")
    return CreatedSpreadsheet(
        id=spreadsheet_id,
        title=props.get("title") or title,
        web_view_link=payload.get("spreadsheetUrl"),
        first_sheet_name=first_sheet_name,
    )


async def create_sheet_tab(access_token: str, spreadsheet_id: str, title: str) -> SheetTab:
    """Append a new tab to a spreadsheet via batchUpdate addSheet."""
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    body = {
        "requests": [
            {
                "addSheet": {
                    "properties": {"title": title},
                }
            }
        ]
    }
    payload = await _send(
        "POST", f"{SHEETS_API_BASE}/{spreadsheet_id}:batchUpdate", access_token, json_body=body, max_attempts=1
    )
    replies = payload.get("replies") or []
    if not replies:
        raise GoogleSheetsAPIError(status=500, code="malformed_response", message="batchUpdate returned no replies")
    props = (replies[0].get("addSheet") or {}).get("properties") or {}
    sheet_id = props.get("sheetId")
    out_title = props.get("title")
    if sheet_id is None or out_title is None:
        raise GoogleSheetsAPIError(status=500, code="malformed_response", message="addSheet reply missing properties")
    return SheetTab(sheet_id=int(sheet_id), title=out_title, index=props.get("index"))


def _column_index_to_letter(index: int) -> str:
    # 0 -> "A", 25 -> "Z", 26 -> "AA"
    letters: list[str] = []
    n = index
    while True:
        letters.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(letters))


async def values_get(
    *,
    access_token: str,
    spreadsheet_id: str,
    ranges: str,
    fields: str | None = None,
) -> dict[str, Any]:
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    params: dict[str, Any] = {}
    # Sheets API rejects ranges="" as an invalid A1 range; omit when callers only want metadata.
    if ranges:
        params["ranges"] = ranges
    if fields:
        params["fields"] = fields
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}"
    return await _send("GET", url, access_token, params=params) or {}


async def values_append(
    *,
    access_token: str,
    spreadsheet_id: str,
    range_: str,
    values: list[list[Any]],
    value_input_option: str = "USER_ENTERED",
    insert_data_option: str = "INSERT_ROWS",
) -> dict[str, Any]:
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{quote(range_, safe='')}:append"
    params = {"valueInputOption": value_input_option, "insertDataOption": insert_data_option}
    body = {"range": range_, "majorDimension": "ROWS", "values": values}
    return await _send("POST", url, access_token, params=params, json_body=body, max_attempts=1) or {}


async def values_update(
    *,
    access_token: str,
    spreadsheet_id: str,
    range_: str,
    values: list[list[Any]],
    value_input_option: str = "USER_ENTERED",
) -> dict[str, Any]:
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{quote(range_, safe='')}"
    params = {"valueInputOption": value_input_option}
    body = {"range": range_, "majorDimension": "ROWS", "values": values}
    return await _send("PUT", url, access_token, params=params, json_body=body) or {}


async def batch_update(
    *,
    access_token: str,
    spreadsheet_id: str,
    requests: list[dict[str, Any]],
) -> dict[str, Any]:
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}:batchUpdate"
    return await _send("POST", url, access_token, json_body={"requests": requests}, max_attempts=1) or {}


async def get_sheet_id_by_title(
    *,
    access_token: str,
    spreadsheet_id: str,
    sheet_title: str,
) -> int | None:
    payload = await values_get(
        access_token=access_token,
        spreadsheet_id=spreadsheet_id,
        ranges="",
        fields="sheets(properties(sheetId,title))",
    )
    for sheet in payload.get("sheets") or []:
        properties = sheet.get("properties") or {}
        if str(properties.get("title")) == sheet_title:
            value = properties.get("sheetId")
            if isinstance(value, int):
                return value
    return None


def _grid_props_from_sheet(sheet: dict[str, Any], *, include_merges: bool = False) -> SheetGridProperties | None:
    props = sheet.get("properties") or {}
    sheet_id = props.get("sheetId")
    title = props.get("title")
    grid = props.get("gridProperties") or {}
    column_count = grid.get("columnCount")
    row_count = grid.get("rowCount")
    if (
        not isinstance(sheet_id, int)
        or not isinstance(title, str)
        or not isinstance(column_count, int)
        or not isinstance(row_count, int)
    ):
        return None
    merges: list[dict[str, int]] | None = None
    if include_merges:
        if type(sheet_id) is not int or type(column_count) is not int or type(row_count) is not int:
            return None
        if sheet_id < 0 or column_count <= 0 or row_count <= 0:
            return None
        raw_merges = sheet.get("merges", [])
        if not isinstance(raw_merges, list):
            return None
        merges = []
        for raw in raw_merges:
            if not isinstance(raw, dict):
                return None
            bounds = {
                "sheetId": raw.get("sheetId", 0),
                "startRowIndex": raw.get("startRowIndex", 0),
                "endRowIndex": raw.get("endRowIndex", row_count),
                "startColumnIndex": raw.get("startColumnIndex", 0),
                "endColumnIndex": raw.get("endColumnIndex", column_count),
            }
            if any(type(value) is not int for value in bounds.values()):
                return None
            if (
                bounds["sheetId"] != sheet_id
                or not 0 <= bounds["startRowIndex"] < bounds["endRowIndex"] <= row_count
                or not 0 <= bounds["startColumnIndex"] < bounds["endColumnIndex"] <= column_count
            ):
                return None
            merges.append(bounds)
    return SheetGridProperties(
        sheet_id=int(sheet_id),
        title=title,
        column_count=int(column_count),
        row_count=int(row_count),
        merges=merges,
        merges_complete=include_merges,
    )


async def get_sheet_grid_properties(
    *,
    access_token: str,
    spreadsheet_id: str,
    sheet_title: str,
    include_merges: bool = False,
) -> SheetGridProperties | None:
    """Return the named tab's grid dimensions, or None if missing or malformed."""
    payload = await values_get(
        access_token=access_token,
        spreadsheet_id=spreadsheet_id,
        ranges="",
        fields=(
            "sheets(properties(sheetId,title,gridProperties(columnCount,rowCount)),merges)"
            if include_merges
            else "sheets(properties(sheetId,title,gridProperties(columnCount,rowCount)))"
        ),
    )
    for sheet in payload.get("sheets") or []:
        if str((sheet.get("properties") or {}).get("title")) != sheet_title:
            continue
        return _grid_props_from_sheet(sheet, include_merges=include_merges)
    return None


async def get_sheet_grid_properties_by_id(
    *,
    access_token: str,
    spreadsheet_id: str,
    sheet_id: int,
) -> SheetGridProperties | None:
    """Return the tab's grid dimensions matched by numeric sheetId, or None."""
    payload = await values_get(
        access_token=access_token,
        spreadsheet_id=spreadsheet_id,
        ranges="",
        fields="sheets(properties(sheetId,title,gridProperties(columnCount,rowCount)))",
    )
    for sheet in payload.get("sheets") or []:
        if (sheet.get("properties") or {}).get("sheetId") != sheet_id:
            continue
        return _grid_props_from_sheet(sheet)
    return None


async def get_sheet_headers(
    *,
    access_token: str,
    spreadsheet_id: str,
    sheet_title: str,
) -> list[SheetHeader]:
    """Return the non-blank cells of row 1 of ``sheet_title`` keyed by A1 column letter."""
    spreadsheet_id = extract_spreadsheet_id(spreadsheet_id)
    a1 = f"{quote_sheet_name(sheet_title)}!A1:ZZZ1"
    encoded = quote(a1, safe="")
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{encoded}"
    payload = await _send("GET", url, access_token) or {}
    values = payload.get("values") or []
    row = values[0] if values else []
    out: list[SheetHeader] = []
    for index, cell in enumerate(row):
        name = str(cell).strip() if cell is not None else ""
        if not name:
            continue
        out.append(SheetHeader(letter=_column_index_to_letter(index), name=name))
    return out
