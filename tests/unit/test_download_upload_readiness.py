"""Uploads must only ever see a downloaded file's final name (SKY-11849).

The async download listener renames a finished download in place moments after the
browser is done with it (``<guid>`` -> ``invoice.pdf``). A storage sync that lists the
download dir inside that window would upload and register the bare name, and a later
sync would add the renamed one — the same bytes registered twice. The save loops call
``downloads_to_save``, which waits out the rename and lists the file's final name.
"""

import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import skyvern.forge.sdk.api.files as files_module
import skyvern.forge.sdk.artifact.storage.base as base_module
import skyvern.forge.sdk.artifact.storage.local as local_module
from skyvern.forge.sdk.api.files import downloads_to_save
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from tests.unit.conftest import fake_download_registration_app
from tests.unit.scoped_asyncio import ScopedAsyncio


@pytest.fixture(autouse=True)
def fast_rename_wait(monkeypatch):
    monkeypatch.setattr(files_module, "PENDING_EXTENSION_RENAME_WAIT_SECONDS", 0.5)
    monkeypatch.setattr(files_module, "PENDING_EXTENSION_RENAME_POLL_SECONDS", 0.02)


@pytest.mark.asyncio
async def test_waits_for_concurrent_rename_and_returns_final_name(tmp_path) -> None:
    bare = tmp_path / "71ee78b7-0000-4000-8000-000000000001"
    bare.write_bytes(b"%PDF- content")
    named = tmp_path / "invoice.pdf"

    async def rename_later() -> None:
        await asyncio.sleep(0.1)
        bare.rename(named)

    rename_task = asyncio.create_task(rename_later())
    result = await downloads_to_save(str(tmp_path), None, None)
    await rename_task

    assert result == [("invoice.pdf", str(named))]


@pytest.mark.asyncio
async def test_returns_original_name_when_no_rename_lands(tmp_path) -> None:
    bare = tmp_path / "71ee78b7-0000-4000-8000-000000000002"
    bare.write_bytes(b"unsniffable bytes")

    assert await downloads_to_save(str(tmp_path), None, None) == [(bare.name, str(bare))]


@pytest.mark.asyncio
async def test_skips_a_file_that_disappears_during_the_wait(tmp_path) -> None:
    doomed = tmp_path / "71ee78b7-0000-4000-8000-000000000003"
    doomed.write_bytes(b"bytes")

    async def delete_later() -> None:
        await asyncio.sleep(0.05)
        doomed.unlink()

    delete_task = asyncio.create_task(delete_later())
    result = await downloads_to_save(str(tmp_path), None, None)
    await delete_task

    assert result == []


@pytest.mark.asyncio
async def test_save_pass_waits_once_for_a_fresh_file_not_once_per_old_extensionless_file(tmp_path, monkeypatch) -> None:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    old_names = {f"00000000-0000-4000-8000-{index:012d}" for index in range(60)}
    for name in old_names:
        (download_dir / name).write_bytes(name.encode())
    fresh = download_dir / "71ee78b7-0000-4000-8000-000000000004"
    fresh.write_bytes(b"%PDF- fresh")
    # The helper's clock runs 10 s ahead, so every file is old except the one dated to match it.
    helper_now = time.time() + 10
    os.utime(fresh, (helper_now, helper_now))
    monkeypatch.setattr(
        files_module, "time", SimpleNamespace(time=lambda: helper_now, time_ns=time.time_ns, monotonic=time.monotonic)
    )

    async def rename_fresh_then_sleep(seconds: float) -> None:
        if fresh.exists():
            fresh.rename(download_dir / "fresh.pdf")
        await asyncio.sleep(seconds)

    monkeypatch.setattr(files_module, "asyncio", ScopedAsyncio(sleep=rename_fresh_then_sleep))
    saved: list[str] = []

    async def register(*, filename: str, **_: str | int | None) -> None:
        saved.append(filename)

    monkeypatch.setattr(local_module, "app", fake_download_registration_app(register, []))
    monkeypatch.setattr(local_module, "get_download_dir", lambda *args, **kwargs: str(download_dir))
    monkeypatch.setattr(base_module, "resolve_download_attempt", AsyncMock(return_value=("wr_1", 1, None)))

    started = time.monotonic()
    await LocalStorage(str(tmp_path / "artifacts")).save_downloaded_files(organization_id="o_1", run_id="wr_1")
    elapsed = time.monotonic() - started

    # Waiting one window per old file would take 60 windows.
    assert elapsed < 5 * files_module.PENDING_EXTENSION_RENAME_WAIT_SECONDS
    assert sorted(saved) == sorted(old_names | {"fresh.pdf"})
