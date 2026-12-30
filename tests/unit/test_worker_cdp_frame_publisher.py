from __future__ import annotations

import asyncio
import base64
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from skyvern.webeye import cdp_frame_publisher as publisher_module
from skyvern.webeye.cdp_frame_publisher import (
    CDPFramePublisher,
    _write_frame_atomically,
    stream_key_for_task,
    stream_key_for_workflow_run,
)

ORG_ID = "o_test_123"
STREAM_KEY = "wr_test_456.png"


class TargetClosedError(Exception):
    """Stand-in named exactly like the driver's teardown class.

    Both stock Playwright and patchright name this class ``TargetClosedError`` while
    exposing it as distinct types, so the publisher classifies it by type name. A local
    look-alike proves that name-based match without importing either driver.
    """


def _make_cdp_session(frame_bytes_seq: list[bytes]) -> MagicMock:
    """CDP session whose ``send`` returns successive base64-encoded PNGs."""
    encoded_seq = [base64.b64encode(b).decode("ascii") for b in frame_bytes_seq]
    call_state = {"i": 0, "screenshot_params": []}

    async def _send(method: str, params: dict | None = None) -> dict:
        if method != "Page.captureScreenshot":
            return {}
        call_state["screenshot_params"].append(params or {})
        idx = min(call_state["i"], len(encoded_seq) - 1)
        call_state["i"] += 1
        return {"data": encoded_seq[idx]}

    session = MagicMock()
    session.send = AsyncMock(side_effect=_send)
    session.detach = AsyncMock()
    session._screenshot_calls = call_state["screenshot_params"]  # for assertions
    return session


def _make_page_with_session(session: MagicMock) -> MagicMock:
    page = MagicMock()
    page.context = MagicMock()
    page.context.new_cdp_session = AsyncMock(return_value=session)
    return page


def _make_browser_state(page: MagicMock | None, *, connected: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        get_working_page=AsyncMock(return_value=page),
        is_connected=lambda: connected,
    )


@pytest.fixture
def streaming_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(publisher_module, "get_skyvern_temp_dir", lambda: str(tmp_path))
    return tmp_path


@pytest.fixture
def fake_storage(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    save_mock = AsyncMock()
    fake_app = SimpleNamespace(
        STORAGE=SimpleNamespace(save_streaming_file=save_mock),
        AGENT_FUNCTION=SimpleNamespace(
            should_publish_streaming_frame=AsyncMock(return_value=True), may_record_runs=lambda _organization_id: True
        ),
    )
    monkeypatch.setattr(publisher_module, "app", fake_app)
    return save_mock


async def _drive_publish_once(pub: CDPFramePublisher) -> None:
    """Call the internal one-frame routine without starting the long-running loop."""
    owner_key = (pub._organization_id, pub._stream_key)
    with publisher_module._ARTIFACT_OWNERS_LOCK:
        publisher_module._ARTIFACT_OWNERS[owner_key] = pub._artifact_owner
    try:
        await pub._publish_one_frame()
    finally:
        with publisher_module._ARTIFACT_OWNERS_LOCK:
            if publisher_module._ARTIFACT_OWNERS.get(owner_key) is pub._artifact_owner:
                publisher_module._ARTIFACT_OWNERS.pop(owner_key)


def _stream_path(temp_dir: Path, stream_key: str = STREAM_KEY) -> Path:
    return temp_dir / ORG_ID / stream_key


def _sentinel_path(temp_dir: Path, stream_key: str = STREAM_KEY) -> Path:
    return temp_dir / ORG_ID / f"{stream_key}.remote"


def _write_test_frame_atomically(temp_dir: Path, stream_key: str, data: bytes) -> bool:
    organization_id = temp_dir.name
    owner = object()
    owner_key = (organization_id, stream_key)
    with publisher_module._ARTIFACT_OWNERS_LOCK:
        publisher_module._ARTIFACT_OWNERS[owner_key] = owner
    try:
        return _write_frame_atomically(temp_dir, stream_key, data, organization_id, owner)
    finally:
        with publisher_module._ARTIFACT_OWNERS_LOCK:
            if publisher_module._ARTIFACT_OWNERS.get(owner_key) is owner:
                publisher_module._ARTIFACT_OWNERS.pop(owner_key)


def test_stream_key_helpers() -> None:
    assert stream_key_for_workflow_run("wr_42") == "wr_42.png"
    assert stream_key_for_task("tsk_7") == "tsk_7.png"


@pytest.mark.asyncio
async def test_publishes_initial_frame_to_streaming_storage(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    frame_bytes = b"\xff\xd8jpegbytes1"
    session = _make_cdp_session([frame_bytes])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)

    target = _stream_path(streaming_temp_dir)
    assert target.exists()
    assert target.read_bytes() == frame_bytes
    fake_storage.assert_awaited_once_with(ORG_ID, STREAM_KEY)
    page.context.new_cdp_session.assert_awaited_once_with(page)


@pytest.mark.asyncio
async def test_publishes_again_when_frame_changes(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"frame-a", b"frame-b"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)
    await _drive_publish_once(pub)

    assert fake_storage.await_count == 2
    assert _stream_path(streaming_temp_dir).read_bytes() == b"frame-b"


@pytest.mark.asyncio
async def test_reattaches_on_page_switch(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session_a = _make_cdp_session([b"frame-a"])
    page_a = _make_page_with_session(session_a)
    session_b = _make_cdp_session([b"frame-b"])
    page_b = _make_page_with_session(session_b)

    current = {"page": page_a}

    async def _get_page() -> MagicMock:
        return current["page"]

    state = SimpleNamespace(get_working_page=_get_page)
    pub = CDPFramePublisher(browser_state=state, stream_key=STREAM_KEY, organization_id=ORG_ID)

    await _drive_publish_once(pub)
    current["page"] = page_b
    await _drive_publish_once(pub)

    page_a.context.new_cdp_session.assert_awaited_once_with(page_a)
    page_b.context.new_cdp_session.assert_awaited_once_with(page_b)
    # Old session must be detached when the page changes.
    session_a.detach.assert_awaited()
    assert _stream_path(streaming_temp_dir).read_bytes() == b"frame-b"


@pytest.mark.asyncio
async def test_no_working_page_is_noop(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(None),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)

    assert not _stream_path(streaming_temp_dir).exists()
    fake_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_capture_screenshot_failure_is_non_fatal(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = MagicMock()
    session.send = AsyncMock(side_effect=RuntimeError("CDP boom"))
    session.detach = AsyncMock()
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    # Must not raise.
    await _drive_publish_once(pub)

    assert not _stream_path(streaming_temp_dir).exists()
    fake_storage.assert_not_awaited()
    # Failed session should be detached so the next tick reattaches.
    session.detach.assert_awaited()


@pytest.mark.parametrize(
    "teardown_exc",
    [
        TargetClosedError("Target page, context or browser has been closed"),
        TargetClosedError("boom"),
        RuntimeError("Connection closed while reading from the driver"),
    ],
    ids=["target_closed_type", "target_closed_type_noncanonical_message", "driver_pipe_message"],
)
@pytest.mark.asyncio
async def test_cdp_session_open_teardown_error_is_debug_and_retried(
    teardown_exc: Exception, fake_storage: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = MagicMock()
    page.context = MagicMock()
    page.context.new_cdp_session = AsyncMock(side_effect=teardown_exc)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    fake_log = SimpleNamespace(debug=MagicMock(), warning=MagicMock())
    monkeypatch.setattr(publisher_module, "LOG", fake_log)

    await _drive_publish_once(pub)
    await _drive_publish_once(pub)

    # A known teardown race is expected and benign: kept at debug, never warned, retried.
    assert page.context.new_cdp_session.await_count == 2
    assert fake_log.debug.call_count == 2
    fake_log.debug.assert_called_with(
        "Could not open CDP session for frame publishing",
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
        exc_info=True,
    )
    fake_log.warning.assert_not_called()
    fake_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_cdp_session_open_unexpected_error_warns_once_then_dedupes(
    fake_storage: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = MagicMock()
    page.context = MagicMock()
    page.context.new_cdp_session = AsyncMock(side_effect=RuntimeError("CDP proxy handshake incompatible"))
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    fake_log = SimpleNamespace(debug=MagicMock(), warning=MagicMock())
    monkeypatch.setattr(publisher_module, "LOG", fake_log)

    await _drive_publish_once(pub)
    await _drive_publish_once(pub)
    await _drive_publish_once(pub)

    # An unexpected, non-teardown attachment failure while the page may still be live must
    # stay visible so persistently blank frames are explainable -- but only the first
    # occurrence warns; subsequent failures in the same streak drop to debug to avoid a flood.
    assert page.context.new_cdp_session.await_count == 3
    fake_log.warning.assert_called_once_with(
        "Could not open CDP session for frame publishing",
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
        exc_info=True,
    )
    assert fake_log.debug.call_count == 2
    fake_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_publish_iteration_failure_remains_warning() -> None:
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(None),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    async def _unexpected_failure() -> None:
        pub._stopped.set()
        raise RuntimeError("unexpected publisher failure")

    pub._publish_one_frame = AsyncMock(side_effect=_unexpected_failure)  # type: ignore[method-assign]

    with capture_logs() as logs:
        await pub._run()

    matching_logs = [log for log in logs if log.get("event") == "CDP frame publish iteration failed"]
    assert len(matching_logs) == 1
    assert matching_logs[0].get("log_level") == "warning"
    assert matching_logs[0].get("stream_key") == STREAM_KEY
    assert matching_logs[0].get("organization_id") == ORG_ID


@pytest.mark.asyncio
async def test_invalid_base64_is_silently_skipped(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = MagicMock()
    # Returning a payload without "data" should not crash; b64 decode error
    # on garbage should also not crash.
    session.send = AsyncMock(return_value={"data": "$$$ not base64 $$$"})
    session.detach = AsyncMock()
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)

    fake_storage.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_is_idempotent(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"x"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
        capture_interval_seconds=10.0,
    )

    await pub.start()
    task_after_first = pub._task
    await pub.start()
    assert pub._task is task_after_first
    await pub.stop()


@pytest.mark.asyncio
async def test_stop_cancels_task_and_detaches_session(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"x"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
        capture_interval_seconds=10.0,
    )

    await pub.start()
    # Yield so the loop has a chance to publish at least one frame.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await pub.stop()

    assert pub._task is None
    assert pub._cdp_session is None
    assert pub._attached_page is None
    # Stop is idempotent.
    await pub.stop()


@pytest.mark.asyncio
async def test_temp_dir_oserror_is_non_fatal(
    streaming_temp_dir: Path, fake_storage: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate a temp dir that cannot be created by patching mkdir.
    real_mkdir = Path.mkdir

    def _boom(self: Path, *args: object, **kwargs: object) -> None:
        if str(self).endswith(ORG_ID):
            raise OSError("disk gone")
        return real_mkdir(self, *args, **kwargs)  # type: ignore[no-any-return]

    monkeypatch.setattr(Path, "mkdir", _boom)

    session = _make_cdp_session([b"frame"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)

    fake_storage.assert_not_awaited()
    # Org directory was never successfully created, so the stream file shouldn't exist.
    assert not (streaming_temp_dir / ORG_ID).exists() or not _stream_path(streaming_temp_dir).exists()


@pytest.mark.asyncio
async def test_retries_after_upload_failure_on_same_bytes(
    streaming_temp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upload failure on tick N must not silently dedupe the same frame on tick N+1."""
    call_state = {"n": 0}

    async def _flaky_save(org: str, key: str) -> None:
        call_state["n"] += 1
        if call_state["n"] == 1:
            raise RuntimeError("transient remote-storage failure")
        # Subsequent calls succeed.

    fake_app = SimpleNamespace(STORAGE=SimpleNamespace(save_streaming_file=AsyncMock(side_effect=_flaky_save)))
    monkeypatch.setattr(publisher_module, "app", fake_app)

    same_frame = b"jpeg-same-bytes"
    session = _make_cdp_session([same_frame, same_frame, same_frame])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await _drive_publish_once(pub)  # save fails; do not mark published
    await _drive_publish_once(pub)  # retry: save succeeds; mark published
    await _drive_publish_once(pub)  # identical bytes already marked => skip

    assert call_state["n"] == 2  # exactly the retry attempted
    assert _stream_path(streaming_temp_dir).read_bytes() == same_frame


def test_write_frame_atomically_writes_bytes_via_tempfile(tmp_path: Path) -> None:
    """The sync helper used by ``_write_frame`` writes via tempfile+replace and
    leaves no ``.tmp`` siblings behind on success."""
    target_dir = tmp_path / "o_org_x"
    assert _write_test_frame_atomically(target_dir, "wr_x.png", b"payload-bytes")

    assert (target_dir / "wr_x.png").read_bytes() == b"payload-bytes"
    # No leftover temp files in the org dir.
    leftovers = [p for p in target_dir.iterdir() if p.name.startswith(".") and p.suffix == ".tmp"]
    assert leftovers == []


@pytest.mark.asyncio
async def test_gate_closed_skips_capture_and_upload(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"framebytes"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    gate = AsyncMock(return_value=False)
    publisher_module.app.AGENT_FUNCTION = SimpleNamespace(should_publish_streaming_frame=gate)

    await _drive_publish_once(pub)

    gate.assert_awaited_once_with(ORG_ID, STREAM_KEY)
    page.context.new_cdp_session.assert_not_awaited()
    fake_storage.assert_not_awaited()
    assert not _stream_path(streaming_temp_dir).exists()


@pytest.mark.asyncio
async def test_gate_error_fails_open_and_publishes(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"framebytes"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    gate = AsyncMock(side_effect=RuntimeError("gate backend down"))
    publisher_module.app.AGENT_FUNCTION = SimpleNamespace(should_publish_streaming_frame=gate)

    await _drive_publish_once(pub)

    fake_storage.assert_awaited_once_with(ORG_ID, STREAM_KEY)


@pytest.mark.asyncio
async def test_gated_skip_does_not_advance_dedupe_digest(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    session = _make_cdp_session([b"framebytes"])
    page = _make_page_with_session(session)
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(page),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    # First save is gated at the storage chokepoint (False), second is a real upload.
    fake_storage.side_effect = [False, None]

    await _drive_publish_once(pub)
    assert pub._last_published_digest is None

    await _drive_publish_once(pub)
    assert pub._last_published_digest is not None
    assert fake_storage.await_count == 2


@pytest.mark.asyncio
async def test_stop_removes_only_current_run_artifacts(streaming_temp_dir: Path, fake_storage: AsyncMock) -> None:
    stream_key = "wr_1.png"
    other_stream_key = "wr_10.png"
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(None, connected=False),
        stream_key=stream_key,
        organization_id=ORG_ID,
    )
    other_pub = CDPFramePublisher(
        browser_state=_make_browser_state(None, connected=False),
        stream_key=other_stream_key,
        organization_id=ORG_ID,
    )

    await pub.start()
    await other_pub.start()
    await pub._write_frame(b"stopped-run-frame")
    await other_pub._write_frame(b"active-run-frame")

    await pub.stop()

    assert not _stream_path(streaming_temp_dir, stream_key).exists()
    assert not _sentinel_path(streaming_temp_dir, stream_key).exists()
    assert _stream_path(streaming_temp_dir, other_stream_key).read_bytes() == b"active-run-frame"
    assert _sentinel_path(streaming_temp_dir, other_stream_key).exists()

    await other_pub.stop()


@pytest.mark.asyncio
async def test_stale_publisher_stop_preserves_replacement_artifacts(
    streaming_temp_dir: Path, fake_storage: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_write_started = threading.Event()
    release_stale_write = threading.Event()
    real_write = _write_frame_atomically

    def _block_stale_write(temp_dir: Path, stream_key: str, data: bytes, organization_id: str, owner: object) -> bool:
        if data == b"stale-frame":
            stale_write_started.set()
            release_stale_write.wait(timeout=5)
        return real_write(temp_dir, stream_key, data, organization_id, owner)

    monkeypatch.setattr(publisher_module, "_write_frame_atomically", _block_stale_write)
    stale_session = _make_cdp_session([b"stale-frame"])
    stale_pub = CDPFramePublisher(
        browser_state=_make_browser_state(_make_page_with_session(stale_session)),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )
    replacement_pub = CDPFramePublisher(
        browser_state=_make_browser_state(None, connected=False),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await stale_pub.start()
    assert await asyncio.to_thread(stale_write_started.wait, 2)
    await replacement_pub.start()
    await replacement_pub._write_frame(b"replacement-frame")

    stale_stop = asyncio.create_task(stale_pub.stop())
    release_stale_write.set()
    await stale_stop

    assert _stream_path(streaming_temp_dir).read_bytes() == b"replacement-frame"
    assert _sentinel_path(streaming_temp_dir).exists()

    await replacement_pub.stop()


@pytest.mark.asyncio
async def test_stop_continues_after_artifact_cleanup_error(
    streaming_temp_dir: Path, fake_storage: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = CDPFramePublisher(
        browser_state=_make_browser_state(None, connected=False),
        stream_key=STREAM_KEY,
        organization_id=ORG_ID,
    )

    await pub.start()
    await pub._write_frame(b"frame")
    frame_path = _stream_path(streaming_temp_dir)
    sentinel_path = _sentinel_path(streaming_temp_dir)
    attempted_paths: list[Path] = []

    def _raise_for_artifacts(path: Path, *args: object, **kwargs: object) -> None:
        attempted_paths.append(path)
        raise OSError("cleanup failed")

    monkeypatch.setattr(Path, "unlink", _raise_for_artifacts)

    await pub.stop()

    assert pub._task is None
    assert frame_path.exists()
    assert sentinel_path.exists()
    assert attempted_paths == [frame_path, sentinel_path]
