import asyncio
import base64
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import structlog

from skyvern.config import settings
from skyvern.constants import CUSTOMER_STORAGE_UPLOAD_MAX_BYTES
from skyvern.exceptions import DownloadFileMaxSizeExceeded
from skyvern.forge import app
from skyvern.forge.sdk.api.files import (
    get_path_for_workflow_download_directory,
    make_run_temp_directory,
    resolve_run_download_id,
    sanitize_filename,
)
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.integrations.action_inputs import text_input
from skyvern.forge.sdk.integrations.http import RECONNECT_REQUIRED_CODE
from skyvern.forge.sdk.integrations.microsoft.client import (
    GRAPH_API_BASE,
    GraphAPIError,
    error_from_response,
    request,
    save_to_file,
)
from skyvern.forge.sdk.integrations.run_downloads import MAX_ITEMS, MAX_TOTAL_BYTES, save_run_downloads
from skyvern.forge.sdk.services.file_download_utils import publish_unique_download
from skyvern.forge.sdk.workflow.run_file_reader import RunFileReader, RunFileReadError

LOG = structlog.get_logger()

# Microsoft requires every chunk but the last to be a multiple of 320 KiB.
UPLOAD_CHUNK_BYTES = 10 * 1024 * 1024
MAX_PAGE_SIZE = 200
_KEEP_BOTH = {"@microsoft.graph.conflictBehavior": "rename"}
_ITEM_REFERENCE = re.compile(r"([A-Za-z0-9!_-]+)/([A-Za-z0-9!_-]+)")
_FOLDER_LINK_REFUSED = (
    "Could not open that folder link. In OneDrive or SharePoint, open the folder, choose Copy link, "
    "and paste that link."
)
_CHECK_FOLDER = "Check it before you run this again."

ERROR_MESSAGES: dict[str, str] = {
    "accessDenied": "This Microsoft account cannot open or change that folder.",
    "quotaLimitReached": "This OneDrive or SharePoint library is full.",
    "uploadInterrupted": (
        f"The upload stopped before Microsoft confirmed it. Some files may already be in the folder. {_CHECK_FOLDER}"
    ),
}


def _max_results(inputs: Mapping[str, Any]) -> int:
    value = inputs.get("max_results")
    if value is None or value == "":
        return 100
    try:
        return max(1, min(int(value), 1000))
    except (TypeError, ValueError):
        raise ValueError("OneDrive and SharePoint: 'max_results' must be a whole number.") from None


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _payload(response: httpx.Response) -> dict[str, Any]:
    if not response.is_success:
        raise error_from_response(response)
    body = _json_object(response)
    if body is None:
        raise _invalid_response(response)
    return body


def _invalid_response(response: httpx.Response) -> GraphAPIError:
    return GraphAPIError(
        status=response.status_code, code="invalidResponse", message="Microsoft Graph sent an unreadable reply"
    )


def _located(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """The item that a shortcut to another library points at, under the shortcut's name; any other item as it is."""
    remote = item.get("remoteItem")
    # A personal account's vault is a remote item without a web address, and Graph refuses to open it.
    if not isinstance(remote, dict) or not item.get("webUrl"):
        return item
    return {**item, **remote, "name": item.get("name")}


def _item_url(drive_id: str, item_id: str) -> str:
    return f"{GRAPH_API_BASE}/drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}"


async def read_item(access_token: str, reference: str) -> tuple[str, str, Mapping[str, Any]]:
    """The drive ID, item ID and properties of the file or folder that a "<driveId>/<itemId>" pair or a "Copy link"
    link names."""
    headers = None
    if pair := _ITEM_REFERENCE.fullmatch(reference):
        url = _item_url(pair[1], pair[2])
    else:
        try:
            link = urlparse(reference)
            is_link = link.scheme == "https" and bool(link.hostname)
        except ValueError:
            is_link = False
        if not is_link:
            raise ValueError(_FOLDER_LINK_REFUSED)
        encoded = base64.urlsafe_b64encode(reference.encode()).decode().rstrip("=")
        url, headers = f"{GRAPH_API_BASE}/shares/u!{encoded}/driveItem", {"Prefer": "redeemSharingLink"}
    response = await request("GET", url, access_token=access_token, headers=headers)
    if response.status_code in (400, 404):
        raise ValueError(_FOLDER_LINK_REFUSED)
    item = _located(_payload(response))
    drive_id = (item.get("parentReference") or {}).get("driveId")
    if not item.get("id") or not drive_id:
        raise ValueError(_FOLDER_LINK_REFUSED)
    return str(drive_id), str(item["id"]), item


async def parse_folder(access_token: str, reference: str) -> tuple[str, str]:
    """The drive ID and item ID of a folder reference that ``read_item`` accepts."""
    if pair := _ITEM_REFERENCE.fullmatch(reference):
        return pair[1], pair[2]
    drive_id, item_id, item = await read_item(access_token, reference)
    if not isinstance(item.get("folder"), dict):
        raise ValueError(_FOLDER_LINK_REFUSED)
    return drive_id, item_id


def _next_link(page: Mapping[str, Any]) -> str | None:
    """The next page's URL, or None for one that would send the account's token anywhere but Microsoft Graph."""
    link = page.get("@odata.nextLink")
    if not isinstance(link, str):
        return None
    try:
        parsed = urlparse(link)
        trusted = parsed.scheme == "https" and parsed.hostname == "graph.microsoft.com"
    except ValueError:
        trusted = False
    return link if trusted else None


async def _children(
    access_token: str, drive_id: str, folder_id: str, limit: int
) -> tuple[list[tuple[str, Mapping[str, Any]]], bool]:
    """Up to ``limit`` items directly in a folder, each with its "<driveId>/<itemId>", and whether there are more."""
    url: str | None = f"{_item_url(drive_id, folder_id)}/children"
    params: dict[str, Any] | None = {
        "$select": "id,name,webUrl,size,lastModifiedDateTime,folder,file,remoteItem",
        "$top": min(limit, MAX_PAGE_SIZE),
    }
    items: list[dict[str, Any]] = []
    page: dict[str, Any] = {}
    while url and len(items) < limit:
        page = _payload(await request("GET", url, access_token=access_token, params=params))
        items.extend(page.get("value") or [])
        url, params = _next_link(page), None
    children = [
        (f"{(item.get('parentReference') or {}).get('driveId') or drive_id}/{item.get('id')}", item)
        for item in map(_located, items[:limit])
    ]
    return children, bool(page.get("@odata.nextLink")) or len(items) > limit


async def list_folder(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    max_results = _max_results(inputs)
    folder = await parse_folder(access_token, text_input(inputs, "folder"))
    children, has_more = await _children(access_token, *folder, max_results)
    files = [
        {
            "id": reference,
            "name": item.get("name"),
            "web_url": item.get("webUrl"),
            "size": item.get("size"),
            "is_folder": item.get("folder") is not None,
            "modified_at": item.get("lastModifiedDateTime"),
        }
        for reference, item in children
    ]
    return {"files": files, "count": len(files), "has_more": has_more}


async def create_folder(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    drive_id, parent_id = await parse_folder(access_token, text_input(inputs, "parent_folder"))
    # Sent once: Microsoft may have created the folder even when its reply was lost.
    response = await request(
        "POST",
        f"{_item_url(drive_id, parent_id)}/children",
        access_token=access_token,
        json={"name": text_input(inputs, "folder_name"), "folder": {}, **_KEEP_BOTH},
        max_attempts=1,
    )
    created = _payload(response)
    if not created.get("id"):
        raise _invalid_response(response)
    return {"id": f"{drive_id}/{created['id']}", "name": created.get("name"), "web_url": created.get("webUrl")}


def _names_to_upload(requested: Any, available: Sequence[str], parameter_keys: Sequence[str]) -> list[str]:
    if requested is None or requested == []:
        names = [name for name in available if name not in parameter_keys]
        if not names:
            raise ValueError("This run has no downloaded files to upload.")
        return names
    if not isinstance(requested, list):
        raise ValueError(  # noqa: TRY004 - the runner shows a ValueError's text to the user.
            "OneDrive and SharePoint: 'file_names' must be a list of file names."
        )
    if any(not isinstance(name, str) or not name.strip() for name in requested):
        raise ValueError("One of the file names is empty.")
    for name in requested:
        if name not in available:
            raise ValueError(f"This run has no file named {name!r}. The run's files are {list(available)}.")
    return list(dict.fromkeys(requested))


def _interrupted(status: int | None = None) -> GraphAPIError:
    return GraphAPIError(
        status=status if status is not None and status >= 400 else 503,
        code="uploadInterrupted",
        message="Microsoft Graph did not confirm the upload",
    )


def _refused(response: httpx.Response) -> GraphAPIError:
    error: GraphAPIError = error_from_response(response)
    return error if error.code in ERROR_MESSAGES else _interrupted(response.status_code)


async def _send_to_session(
    method: str, upload_url: str, timeout: float, max_attempts: int = 1, **kwargs: Any
) -> httpx.Response:
    # The upload URL carries its own authorization, and Microsoft can refuse a request that adds an account's token.
    try:
        return await request(
            method, upload_url, access_token=None, max_attempts=max_attempts, timeout=timeout, **kwargs
        )
    except GraphAPIError as e:
        raise _interrupted(e.status) from None


async def _cancel_session(upload_url: str) -> None:
    try:
        status: int | None = (await _send_to_session("DELETE", upload_url, 30.0)).status_code
    except Exception:  # noqa: BLE001 - the caller is already raising the failure that matters.
        status = None
    if status is None or status >= 400:
        LOG.warning("OneDrive upload session could not be cancelled", status_code=status)


async def _next_expected_byte(upload_url: str) -> int | None:
    response = await _send_to_session("GET", upload_url, 30.0, max_attempts=3)
    ranges = (_json_object(response) or {}).get("nextExpectedRanges") if response.is_success else None
    first = str(ranges[0]).partition("-")[0] if isinstance(ranges, list) and ranges else ""
    return int(first) if first.isdecimal() else None


async def _upload_chunks(upload_url: str, path: str, size: int) -> dict[str, Any]:
    with await asyncio.to_thread(open, path, "rb") as file:
        start, end = 0, 0
        while end < size:
            end = min(start + UPLOAD_CHUNK_BYTES, size)
            await asyncio.to_thread(file.seek, start)
            chunk = await asyncio.to_thread(file.read, end - start)
            if len(chunk) != end - start:
                raise _interrupted()
            response = await _send_to_session(
                "PUT",
                upload_url,
                120.0,
                max_attempts=3,
                content=chunk,
                headers={"Content-Range": f"bytes {start}-{end - 1}/{size}"},
            )
            if response.status_code == 416:
                # Microsoft already holds all or part of a resent chunk, and says which byte it needs next.
                end = await _next_expected_byte(upload_url) or 0
                if not start < end < size:
                    raise _refused(response)
            elif end < size and response.status_code != 202:
                raise _refused(response)
            start = end
    item = _json_object(response) if response.status_code in (200, 201) else None
    if item is None or not item.get("id"):
        raise _refused(response)
    return item


async def _upload_file(access_token: str, drive_id: str, folder_id: str, name: str, path: str) -> dict[str, Any]:
    size = os.path.getsize(path)
    if size == 0:
        raise ValueError(f"'{name}' is empty, so it was not uploaded.")
    session = _payload(
        await request(
            "POST",
            f"{_item_url(drive_id, folder_id)}:/{quote(name, safe='')}:/createUploadSession",
            access_token=access_token,
            json={"item": _KEEP_BOTH},
        )
    )
    upload_url = session.get("uploadUrl")
    if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
        raise _interrupted()
    try:
        item = await _upload_chunks(upload_url, path, size)
    except BaseException:
        await _cancel_session(upload_url)
        raise
    return {
        "name": item.get("name") or name,
        "id": f"{drive_id}/{item['id']}",
        "web_url": item.get("webUrl"),
        "size": size,
    }


def _already_uploaded(count: int, *, advise: bool = True) -> str:
    if not count:
        return ""
    done = f"Files already uploaded to the folder: {count}."
    return f"{done} {_CHECK_FOLDER}" if advise else done


async def _upload_run_file(
    access_token: str, drive_id: str, folder_id: str, reader: RunFileReader, name: str, parameter_keys: Sequence[str]
) -> dict[str, Any]:
    staging = make_run_temp_directory("onedrive_upload_")
    try:
        path = await reader.fetch(name, staging)
        file_name = os.path.basename(path) if name in parameter_keys else name
        return await _upload_file(access_token, drive_id, folder_id, file_name, path)
    finally:
        await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)


async def upload_files(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    drive_id, folder_id = await parse_folder(access_token, text_input(inputs, "folder"))
    run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)
    parameter_keys = run_context.file_url_parameter_keys()
    reader = RunFileReader(
        run_context,
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
        max_bytes=CUSTOMER_STORAGE_UPLOAD_MAX_BYTES,
    )
    names = _names_to_upload(inputs.get("file_names"), await reader.names(), parameter_keys)
    uploaded: list[dict[str, Any]] = []
    for name in names:
        try:
            uploaded.append(await _upload_run_file(access_token, drive_id, folder_id, reader, name, parameter_keys))
        except GraphAPIError as e:
            # The uploadInterrupted sentence already says to check the folder.
            e.finished_before = _already_uploaded(len(uploaded), advise=e.code != "uploadInterrupted")
            raise
        except (RunFileReadError, OSError, ValueError) as e:
            # An OSError's own text carries the local path.
            reason = f"Could not read the file {name!r} ({type(e).__name__})." if isinstance(e, OSError) else str(e)
            raise ValueError(f"{reason} {_already_uploaded(len(uploaded))}".rstrip()) from None
    return {"files": uploaded, "count": len(uploaded)}


def _item_error(reference: str, error: Exception) -> dict[str, str]:
    if isinstance(error, GraphAPIError):
        code = error.code or f"http_{error.status}"
    elif isinstance(error, DownloadFileMaxSizeExceeded):
        code = "file_too_large"
    else:
        code = "cannot_open_item" if isinstance(error, ValueError) else type(error).__name__
    return {"item": reference, "error": code}


async def _files_named(access_token: str, reference: str) -> tuple[list[tuple[str, str, Mapping[str, Any]]], bool]:
    """The file a reference names, or the files directly in the folder it names, and whether that folder has more
    items than one step reads. Each file has its ID and what an error calls it: the user's own reference, or its ID."""
    drive_id, item_id, item = await read_item(access_token, reference)
    if item.get("folder") is None:
        return [(f"{drive_id}/{item_id}", reference, item)], False
    children, has_more = await _children(access_token, drive_id, item_id, MAX_ITEMS)
    return [(child_id, child_id, child) for child_id, child in children if child.get("file") is not None], has_more


async def _download_file(access_token: str, file_id: str, name: str, directory: Path) -> str:
    drive_id, item_id = file_id.split("/")
    # Answered with a redirect, not the bytes. It is not followed here because the token must not go with it.
    response = await request("GET", f"{_item_url(drive_id, item_id)}/content", access_token=access_token)
    if response.status_code >= 400:
        raise error_from_response(response)
    address = response.headers.get("Location", "")
    if not address.startswith("https://"):
        raise _invalid_response(response)
    descriptor, staged = tempfile.mkstemp(dir=directory, prefix=".onedrive-download-", suffix=".part")
    os.close(descriptor)
    try:
        await save_to_file(address, staged, max_size_mb=settings.MAX_HTTP_DOWNLOAD_FILE_SIZE // (1024 * 1024))
        return str(publish_unique_download(Path(staged), directory, sanitize_filename(name).strip(". ") or item_id))
    finally:
        Path(staged).unlink(missing_ok=True)


async def download_files(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    references = inputs.get("items")
    if not isinstance(references, list) or any(not isinstance(item, str) or not item.strip() for item in references):
        raise ValueError("OneDrive and SharePoint: 'items' must be a list of file or folder links or IDs.")
    run_download_id = resolve_run_download_id(skyvern_context.current(), fallback_run_id=workflow_run_id)
    directory = get_path_for_workflow_download_directory(run_download_id)
    wanted: dict[str, tuple[str, Mapping[str, Any]]] = {}
    errors: list[dict[str, str]] = []
    for reference in map(str.strip, references):
        if len(wanted) > MAX_ITEMS:
            errors.append({"item": reference, "error": "item_limit_exceeded"})
            continue
        try:
            named, has_more = await _files_named(access_token, reference)
        except (GraphAPIError, ValueError) as e:
            if isinstance(e, GraphAPIError) and e.code == RECONNECT_REQUIRED_CODE:
                raise
            errors.append(_item_error(reference, e))
            continue
        for file_id, label, item in named:
            wanted.setdefault(file_id, (label, item))
        if has_more or len(wanted) > MAX_ITEMS:
            errors.append({"item": reference, "error": "item_limit_exceeded"})
    files: list[dict[str, Any]] = []
    total_bytes = 0
    for file_id, (label, item) in list(wanted.items())[:MAX_ITEMS]:
        size = item.get("size") or 0
        if size > settings.MAX_HTTP_DOWNLOAD_FILE_SIZE:
            errors.append({"item": label, "error": "file_too_large"})
            continue
        if total_bytes + size > MAX_TOTAL_BYTES:
            errors.append({"item": label, "error": "total_size_limit_exceeded"})
            continue
        try:
            path = await _download_file(access_token, file_id, str(item.get("name") or ""), directory)
        except (GraphAPIError, DownloadFileMaxSizeExceeded, OSError) as e:
            if not files and isinstance(e, GraphAPIError) and e.code == RECONNECT_REQUIRED_CODE:
                raise
            errors.append(_item_error(label, e))
            continue
        # Left over the limit, so every later file is refused without being downloaded.
        total_bytes += os.path.getsize(path)
        if total_bytes > MAX_TOTAL_BYTES:
            os.unlink(path)
            errors.append({"item": label, "error": "total_size_limit_exceeded"})
            continue
        files.append({"id": file_id, "path": path})
    return await save_run_downloads(
        organization_id=organization_id,
        run_download_id=run_download_id,
        workflow_run_id=workflow_run_id,
        files=files,
        errors=errors,
        failure="OneDrive and SharePoint: some items could not be downloaded. The step's errors list says which.",
    )


async def folder_options(access_token: str, parent: str | None) -> tuple[list[dict[str, str]], bool]:
    """The top-level folders of the account's own OneDrive."""
    page = _payload(
        await request(
            "GET",
            f"{GRAPH_API_BASE}/me/drive/root/children",
            access_token=access_token,
            params={"$select": "id,name,folder,webUrl,parentReference,remoteItem"},
            max_attempts=1,
        )
    )
    options: list[dict[str, str]] = []
    for item in map(_located, page.get("value") or []):
        item_id, drive_id = item.get("id"), (item.get("parentReference") or {}).get("driveId")
        if item.get("folder") is not None and item_id and drive_id:
            options.append({"value": f"{drive_id}/{item_id}", "label": str(item.get("name") or item_id)})
    return options, bool(page.get("@odata.nextLink"))


CALLS = {
    "upload_files": upload_files,
    "list_folder": list_folder,
    "create_folder": create_folder,
    "download_files": download_files,
}
OPTIONS = {"folders": folder_options}
# Moving many files can take longer than a cached token has left.
LONG_CALLS = frozenset({"upload_files", "download_files"})
