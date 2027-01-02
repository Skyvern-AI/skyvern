import base64
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import unquote

import httpx
import pytest

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.integrations import http as integrations_http
from skyvern.forge.sdk.integrations.action_runners import ActionRunFailed
from skyvern.forge.sdk.integrations.microsoft import onedrive
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from tests.unit.scoped_asyncio import ScopedAsyncio

ORG, RUN, LATER_RUN, LAST_RUN = "o_test", "wr_test", "wr_later", "wr_last"
FOLDER_LINK = "https://contoso.sharepoint.com/:f:/s/Team/abc?e=1#x"
FILE_LINK = "https://contoso.sharepoint.com/:b:/s/Team/def?e=2"
CUSTOMER_FILE = b"the customer's own file"
# Files outside the folder: one with the name of a file in it, and one over the size limit the test sets.
ELSEWHERE = {"TWIN": ("100% #1.pdf", b"another file"), "BIG": ("big.bin", b"x" * (1024 * 1024 + 1))}


class FakeGraph:
    """One library folder, ``b!drive/FOLDER``, that handles a name clash as each upload session asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.files: dict[str, bytes] = {"100% #1.pdf": CUSTOMER_FILE}
        self.sessions: list[dict[str, Any]] = []
        # What goes wrong with the next chunks: "503" and "lost" lose the chunk, "unread" loses only the reply to it,
        # and "partly" keeps its first five bytes.
        self.trouble: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode()
        if request.url.host == "upload.example.test":
            return self.put(request, self.sessions[int(path.rsplit("/", 1)[1])])
        if request.url.host == "files.example.test":
            return self.serve(path.removeprefix("/"))
        file_share = base64.urlsafe_b64encode(FILE_LINK.encode()).decode().rstrip("=")
        if f"/shares/u!{file_share}/" in path:
            return self.item("ID1", "100% #1.pdf")
        if "/items/" in path and (last := path.rsplit("/", 1)[1]) in (*ELSEWHERE, "GONE"):
            return self.item(last, ELSEWHERE[last][0]) if last in ELSEWHERE else httpx.Response(404, json={})
        if "/shares/u!" in path or path.endswith("/items/FOLDER"):
            return httpx.Response(200, json={"id": "FOLDER", "parentReference": {"driveId": "b!drive"}, "folder": {}})
        if "/items/FOLDER/children" in path:
            children = [
                {"id": f"ID{number}", "name": name, "size": len(data), "file": {}}
                for number, (name, data) in enumerate(self.files.items(), 1)
            ]
            return httpx.Response(200, json={"value": [*children, {"id": "SUB", "name": "Old", "folder": {}}]})
        if path.endswith("/content"):
            return httpx.Response(302, headers={"Location": f"https://files.example.test/{path.split('/')[-2]}"})
        folder, name, _ = path.split(":/")
        assert request.method == "POST" and folder == "/v1.0/drives/b%21drive/items/FOLDER"
        self.sessions.append({"name": unquote(name), "data": b"", **json.loads(request.content)["item"]})
        return httpx.Response(200, json={"uploadUrl": f"https://upload.example.test/s/{len(self.sessions) - 1}"})

    def item(self, item_id: str, name: str) -> httpx.Response:
        item = {"id": item_id, "name": name, "parentReference": {"driveId": "b!drive"}, "file": {}}
        return httpx.Response(200, json=item)

    def serve(self, item_id: str) -> httpx.Response:
        if item_id in ELSEWHERE:
            return httpx.Response(200, content=ELSEWHERE[item_id][1])
        data = list(self.files.values())[int(item_id.removeprefix("ID")) - 1]
        if self.trouble and self.trouble.pop(0) == "cut":

            async def cut() -> AsyncIterator[bytes]:
                yield data[:5]
                raise httpx.ReadError("cut")

            return httpx.Response(200, content=cut())
        return httpx.Response(200, content=data)

    def put(self, request: httpx.Request, session: dict[str, Any]) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"nextExpectedRanges": [f"{len(session['data'])}-"]})
        trouble = self.trouble.pop(0) if self.trouble else None
        if trouble == "partly":
            session["data"] += request.content[:5]
            return httpx.Response(503)
        if trouble == "503":
            return httpx.Response(503)
        if trouble == "lost":
            raise httpx.ConnectError("lost")
        reply = self.receive(request, session)
        if trouble == "unread":
            raise httpx.ReadError("unread")
        return reply

    def receive(self, request: httpx.Request, session: dict[str, Any]) -> httpx.Response:
        sent, _, size = request.headers["Content-Range"].removeprefix("bytes ").partition("/")
        if int(sent.partition("-")[0]) < len(session["data"]):
            return httpx.Response(416, json={"error": {"code": "invalidRange", "message": "x"}})
        assert sent == f"{len(session['data'])}-{len(session['data']) + len(request.content) - 1}"
        session["data"] += request.content
        if len(session["data"]) < int(size):
            return httpx.Response(202, json={"nextExpectedRanges": [f"{len(session['data'])}-"]})
        name = session["name"]
        if name in self.files and session.get("@microsoft.graph.conflictBehavior") == "rename":
            name = f"{Path(name).stem} 1{Path(name).suffix}"
        self.files[name] = session["data"]
        return httpx.Response(201, json={"id": f"ID{len(self.files)}", "name": name, "webUrl": f"https://w/{name}"})


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    async def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr(integrations_http, "asyncio", ScopedAsyncio(sleep=no_wait))
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(fake))
    )
    return fake


@pytest.fixture
def downloads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, bytes]:
    """The run's downloaded files by name; a test may change the dict before it uploads. A later run starts empty."""
    files = {
        "big.csv": bytes(range(256)) * (onedrive.UPLOAD_CHUNK_BYTES // 256) + b"end",
        "100% #1.pdf": b"from the run",
    }
    held = {RUN: files, LATER_RUN: {}, LAST_RUN: {}}
    run_dir = tmp_path / RUN
    run_dir.mkdir()

    async def get_current_attempt_downloaded_files(organization_id: str, run_id: str) -> list[FileInfo]:
        for name, data in files.items():
            (run_dir / name).write_bytes(data)
        return [FileInfo(url=str(tmp_path / run_id / name), filename=name) for name in held[run_id]]

    async def save_downloaded_files(organization_id: str, run_id: str, files: Mapping[str, str]) -> None:
        held[run_id].update({name: Path(path).read_bytes() for name, path in files.items()})

    context = WorkflowRunContext("t", "w_1", "wpid_1", RUN, MagicMock())
    context.organization_id = ORG
    monkeypatch.setattr(settings, "DOWNLOAD_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "TEMP_PATH", str(tmp_path / "temp"))
    monkeypatch.setattr(
        app,
        "STORAGE",
        SimpleNamespace(
            get_current_attempt_downloaded_files=get_current_attempt_downloaded_files,
            save_downloaded_files=save_downloaded_files,
        ),
    )
    monkeypatch.setattr(
        app, "WORKFLOW_CONTEXT_MANAGER", SimpleNamespace(get_workflow_run_context=lambda _run_id: context)
    )
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("folder", "file_names", "uploaded", "trouble"),
    [
        (FOLDER_LINK, None, ["big.csv", "100% #1 1.pdf"], []),
        ("b!drive/FOLDER", ["100% #1.pdf"], ["100% #1 1.pdf"], []),
        (FOLDER_LINK, None, ["big.csv", "100% #1 1.pdf"], ["503", "lost", "", "503"]),
        (FOLDER_LINK, None, ["big.csv", "100% #1 1.pdf"], ["unread"]),
        (FOLDER_LINK, None, ["big.csv", "100% #1 1.pdf"], ["partly", "", "partly"]),
    ],
    ids=[
        "every-download-to-a-link",
        "one-name-to-a-picked-folder",
        "chunks-lost-on-the-way",
        "a-chunk-received-but-its-reply-lost",
        "only-the-start-of-a-chunk-kept",
    ],
)
async def test_every_file_goes_to_onedrive_and_comes_back_whole(
    monkeypatch: pytest.MonkeyPatch,
    graph: FakeGraph,
    downloads: dict[str, bytes],
    folder: str,
    file_names: list[str] | None,
    uploaded: list[str],
    trouble: list[str],
) -> None:
    """An upload whose name exists overwrites the customer's file, one failed chunk loses or doubles the upload, a
    download comes back cut short, or one bad item or a repeated name loses the other files."""
    graph.trouble = list(trouble)

    output = await onedrive.CALLS["upload_files"]("token", {"folder": folder, "file_names": file_names}, ORG, RUN)
    graph.trouble = ["cut"]
    downloaded = await onedrive.CALLS["download_files"]("token", {"items": [folder]}, ORG, LATER_RUN)

    assert {file["filename"]: Path(file["url"]).read_bytes() for file in downloaded["files"]} == {
        name.replace("#", ""): data for name, data in graph.files.items()
    }
    assert downloaded["errors"] == []

    monkeypatch.setattr(settings, "MAX_HTTP_DOWNLOAD_FILE_SIZE", 1024 * 1024)
    items = ["b!drive/GONE", FILE_LINK, "b!drive/BIG", "b!drive/TWIN"]
    with pytest.raises(ActionRunFailed) as failed:
        await onedrive.CALLS["download_files"]("token", {"items": items}, ORG, LAST_RUN)
    assert {file["id"]: Path(file["url"]).read_bytes() for file in failed.value.output["files"]} == {
        "b!drive/ID1": CUSTOMER_FILE,
        "b!drive/TWIN": ELSEWHERE["TWIN"][1],
    }
    assert failed.value.output["errors"] == [
        {"item": "b!drive/GONE", "error": "cannot_open_item"},
        {"item": "b!drive/BIG", "error": "file_too_large"},
    ]

    assert graph.files.pop("100% #1.pdf") == CUSTOMER_FILE
    sent = {"big.csv": downloads["big.csv"], "100% #1 1.pdf": downloads["100% #1.pdf"]}
    assert graph.files == {name: sent[name] for name in uploaded}
    assert [file["name"] for file in output["files"]] == uploaded and output["count"] == len(uploaded)
    assert all(file["id"].startswith("b!drive/ID") for file in output["files"])
    for request in graph.requests:
        assert ("Authorization" in request.headers) == (request.url.host == "graph.microsoft.com")
