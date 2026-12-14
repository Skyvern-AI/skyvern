"""Regression tests for the ExecutionChannel driver lifecycle (SKY-12524)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


class _FakeCdpSession:
    def __init__(self) -> None:
        self.detached = False

    async def send(self, method: str, params: dict | None = None) -> None:
        return None

    async def detach(self) -> None:
        self.detached = True


class _FakePwPage:
    def __init__(self, context: _FakeContext) -> None:
        self.url = "https://example.com"
        self.context = context

    async def add_init_script(self, *args: object, **kwargs: object) -> None:
        return None

    async def evaluate(self, *args: object, **kwargs: object) -> None:
        return None

    def on(self, *args: object, **kwargs: object) -> None:
        return None

    def remove_listener(self, *args: object, **kwargs: object) -> None:
        return None


class _FakeContext:
    def __init__(self) -> None:
        self.pages: list[_FakePwPage] = [_FakePwPage(self)]

    async def new_cdp_session(self, page: object) -> _FakeCdpSession:
        return _FakeCdpSession()


def _fake_message_channel(browser_session_id: str, client_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        client_id=client_id,
        organization_id="org_exec",
        browser_session=SimpleNamespace(persistent_browser_session_id=browser_session_id),
        channel_key=("org_exec", browser_session_id, client_id),
    )


@pytest.mark.asyncio
async def test_execution_for_message_channel_releases_adopted_browser_state_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local-dev path (no VncChannel registered for the client) adopts a
    browser_session-scoped browser_state via wait_for_browser_state, whose docstring hands
    ownership to the caller. execution_for_message_channel must give it back on every exit or
    the adopted Playwright driver + CDP websocket leaks once per JS-exec/message operation,
    not just once per connection."""
    from skyvern.forge import app as forge_app
    from skyvern.forge.sdk.routes.streaming import screencast
    from skyvern.forge.sdk.routes.streaming.channels import execution as execution_module

    browser_session_id = "pbs_exec_leak_check"
    browser_state = SimpleNamespace(get_working_page=AsyncMock(return_value=MagicMock()))
    message_channel = _fake_message_channel(browser_session_id, "client_exec_leak_check")

    monkeypatch.setattr(execution_module, "get_vnc_channel", lambda _channel_key: None)
    monkeypatch.setattr(
        forge_app,
        "PERSISTENT_SESSIONS_MANAGER",
        SimpleNamespace(get_session=AsyncMock(return_value=SimpleNamespace(status="running"))),
    )
    monkeypatch.setattr(screencast, "wait_for_browser_state", AsyncMock(return_value=browser_state))
    release_browser_state = AsyncMock()
    monkeypatch.setattr(screencast, "release_browser_state", release_browser_state)

    async with execution_module.execution_for_message_channel(message_channel):
        pass

    release_browser_state.assert_awaited_once_with(browser_state, "browser_session", browser_session_id)
