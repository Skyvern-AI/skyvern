from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from skyvern.forge.sdk.integrations.google import client as google_client


@pytest.fixture
def mock_sheets_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], None]]:
    def install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", fake_async_client)
        google_client.reset_shared_clients()

    yield install
    google_client.reset_shared_clients()
