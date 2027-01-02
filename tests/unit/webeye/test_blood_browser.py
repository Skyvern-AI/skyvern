from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from skyvern.config import settings
from skyvern.webeye import browser_factory as factory_module
from skyvern.webeye.browser_factory import BrowserContextFactory


@pytest.mark.asyncio
async def test_blood_browser_is_registered_and_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "blood-browser" in BrowserContextFactory._creators
    monkeypatch.setattr(settings, "BLOOD_BROWSER_PATH", None)
    monkeypatch.delenv("BLOOD_BROWSER_PATH", raising=False)
    monkeypatch.setattr(factory_module.shutil, "which", lambda _name: None)

    with pytest.raises(RuntimeError, match="Blood Browser executable not found"):
        await factory_module._create_blood_browser(playwright=MagicMock())


@pytest.mark.asyncio
async def test_blood_browser_uses_remote_browser_address_when_provided(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_context = MagicMock()
    fake_artifacts = MagicMock()
    connect_mock = AsyncMock(return_value=(fake_context, fake_artifacts, None))
    monkeypatch.setattr(factory_module, "_connect_to_cdp_browser", connect_mock)

    ctx, artifacts, cleanup = await factory_module._create_blood_browser(
        playwright=MagicMock(),
        browser_address="ws://127.0.0.1:19222/devtools/browser/test",
    )

    assert ctx is fake_context
    assert artifacts is fake_artifacts
    assert cleanup is None
    connect_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_blood_browser_launches_cdp_server_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BLOOD_BROWSER_PATH", "/usr/local/bin/blood-browser")
    monkeypatch.setattr(factory_module, "_find_free_local_port", lambda: 19333)
    monkeypatch.setattr(factory_module, "_wait_for_blood_cdp", AsyncMock(return_value=None))

    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    popen_mock = MagicMock(return_value=fake_proc)
    monkeypatch.setattr(factory_module.subprocess, "Popen", popen_mock)

    fake_context = MagicMock()
    fake_artifacts = MagicMock()
    cdp_cleanup = AsyncMock()
    connect_mock = AsyncMock(return_value=(fake_context, fake_artifacts, cdp_cleanup))
    monkeypatch.setattr(factory_module, "_connect_to_cdp_browser", connect_mock)

    ctx, artifacts, cleanup = await BrowserContextFactory._creators["blood-browser"](
        playwright=MagicMock(),
    )

    assert ctx is fake_context
    assert artifacts is fake_artifacts
    popen_mock.assert_called_once()
    assert popen_mock.call_args.args[0] == [
        "/usr/local/bin/blood-browser",
        "serve",
        "--cdp",
        "--host",
        "127.0.0.1",
        "--port",
        "19333",
    ]
    assert connect_mock.await_args.args[1] == "http://127.0.0.1:19333"
    assert cleanup is not None

    await cleanup()
    cdp_cleanup.assert_awaited_once()
    fake_proc.terminate.assert_called_once()


@pytest.mark.asyncio
async def test_blood_browser_terminates_process_if_cdp_connect_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BLOOD_BROWSER_PATH", "/usr/local/bin/blood-browser")
    monkeypatch.setattr(factory_module, "_find_free_local_port", lambda: 19334)
    monkeypatch.setattr(factory_module, "_wait_for_blood_cdp", AsyncMock(return_value=None))

    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    monkeypatch.setattr(factory_module.subprocess, "Popen", MagicMock(return_value=fake_proc))
    monkeypatch.setattr(factory_module, "_connect_to_cdp_browser", AsyncMock(side_effect=RuntimeError("cdp failed")))

    with pytest.raises(RuntimeError, match="cdp failed"):
        await factory_module._create_blood_browser(playwright=MagicMock())

    fake_proc.terminate.assert_called_once()
