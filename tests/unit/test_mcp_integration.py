from __future__ import annotations

import httpx
import pytest

from skyvern.cli.core.result import ErrorCode
from skyvern.cli.mcp_tools import integration
from skyvern.client import AsyncSkyvern


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["timeout", "bad_gateway"])
async def test_a_change_whose_answer_is_lost_is_sent_once(monkeypatch: pytest.MonkeyPatch, lost: str) -> None:
    """A retry, or a reply that says nothing was run, sends the same email twice."""
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        if lost == "timeout":
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as transport:
        client = AsyncSkyvern(api_key="test", base_url="http://skyvern.test", httpx_client=transport)
        monkeypatch.setattr(integration, "get_skyvern", lambda: client)
        result = await integration.skyvern_integration("run", "mail", "send", "oac_1", {"to": "a@example.com"})

    assert sent == ["POST /api/v1/integrations/actions/run"]
    assert result["ok"] is False
    assert result["error"]["code"] == ErrorCode.TIMEOUT
    assert "may have been carried out" in result["error"]["message"]
