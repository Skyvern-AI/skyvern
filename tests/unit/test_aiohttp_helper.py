import gzip
import json
import os
import socket
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from skyvern.exceptions import BlockedHost, HttpException
from skyvern.forge import app as forge_app
from skyvern.forge.sdk.core import aiohttp_helper as aiohttp_helper_module
from skyvern.forge.sdk.core.aiohttp_helper import (
    SSRFGuardedResolver,
    aiohttp_delete,
    aiohttp_get_json,
    aiohttp_post,
    aiohttp_request,
)
from skyvern.forge.sdk.core.http_request_authorization import CALL_REDIRECT_POLICY, GuardedHTTPHopResponse
from skyvern.settings_manager import SettingsManager
from skyvern.utils.url_validators import MAX_SAFE_REDIRECTS, validate_fetch_url


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolves_public(host: str, port: int | None, *args: object, **kwargs: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port or 0))]

    monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", resolves_public)


@pytest.fixture(autouse=True)
def stream_mocked_aiohttp_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    original_reader = aiohttp_helper_module.read_response_body_limited

    async def read_response_body(response: aiohttp.ClientResponse, limit_bytes: int, url: str) -> bytes:
        if not isinstance(response, AsyncMock):
            return await original_reader(response, limit_bytes, url)
        content_type = response.headers.get("Content-Type", "")
        if "json" in content_type:
            body = json.dumps(await response.json()).encode()
        else:
            body = (await response.text()).encode()
        if len(body) > limit_bytes:
            raise HttpException(413, url, "Response body exceeds its size limit")
        return body

    monkeypatch.setattr(aiohttp_helper_module, "read_response_body_limited", read_response_body)


def allow_loopback_redirect_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve_local_fetch(url: str) -> tuple[str, tuple[str, ...]]:
        return url, ("127.0.0.1",)

    def resolve_local_redirect(_url: str, location: str) -> tuple[str, tuple[str, ...]]:
        return location, ("127.0.0.1",)

    monkeypatch.setattr(
        "skyvern.forge.sdk.core.aiohttp_helper.validate_fetch_url_with_resolved_ips",
        resolve_local_fetch,
    )
    monkeypatch.setattr(
        "skyvern.forge.sdk.core.aiohttp_helper.validate_redirect_url_with_resolved_ips",
        resolve_local_redirect,
    )


@pytest.mark.asyncio
async def test_aiohttp_delete_propagates_http_exception_after_retries() -> None:
    url = "https://example.com/object/item/item_test"
    mock_response = AsyncMock()
    mock_response.status = 404
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.delete = MagicMock(return_value=mock_response)

    with (
        patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session),
        pytest.raises(HttpException) as exc_info,
    ):
        await aiohttp_delete(url, retry=1)

    assert exc_info.value.status_code == 404
    assert exc_info.value.url == url
    assert mock_session.delete.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("helper", "method"), [(aiohttp_get_json, "get"), (aiohttp_post, "post")])
async def test_exhausted_retries_keep_the_last_http_status_as_the_cause(helper: Any, method: str) -> None:
    mock_response = AsyncMock()
    mock_response.status = 404
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    setattr(mock_session, method, MagicMock(return_value=mock_response))

    with (
        patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session),
        pytest.raises(Exception) as exc_info,
    ):
        await helper("https://example.com/object/item/item_test", retry=1)

    assert isinstance(exc_info.value.__cause__, HttpException)
    assert exc_info.value.__cause__.status_code == 404


@pytest.mark.asyncio
async def test_ssrf_guarded_resolver_blocks_dns_rebind_after_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    dns_answers = iter(
        [
            [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))],
            [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.169.254", 0))],
        ]
    )

    def rebinding_dns(host: str, port: int | None, *args: object, **kwargs: object) -> list[object]:
        return next(dns_answers)

    monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", rebinding_dns)

    assert validate_fetch_url("https://rebind.example.test/file.pdf") is not None
    with pytest.raises(BlockedHost):
        await SSRFGuardedResolver().resolve("rebind.example.test", 443)


@pytest.mark.asyncio
async def test_ssrf_guarded_resolver_uses_pinned_ips_without_resolving(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_dns(host: str, port: int | None, *args: object, **kwargs: object) -> list[object]:
        raise AssertionError("pinned host should not be re-resolved")

    resolver = SSRFGuardedResolver()
    resolver.pin_url_ips("https://rebind.example.test/file.pdf", ("93.184.216.34",))
    monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", unexpected_dns)

    results = await resolver.resolve("rebind.example.test", 443)

    assert [result["host"] for result in results] == ["93.184.216.34"]


@pytest.mark.asyncio
async def test_aiohttp_request_trusts_internal_proxy_without_trusting_target() -> None:
    captured_resolver: SSRFGuardedResolver | None = None

    def capture_connector(resolver: SSRFGuardedResolver | None = None) -> object:
        nonlocal captured_resolver
        captured_resolver = resolver
        return object()

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(return_value=mock_response)

    with (
        patch("skyvern.forge.sdk.core.aiohttp_helper.ssrf_guarded_tcp_connector", side_effect=capture_connector),
        patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session),
    ):
        await aiohttp_request(
            method="GET",
            url="https://example.com/api",
            proxy="http://127.0.0.1:8080",
        )

    assert captured_resolver is not None
    proxy_results = await captured_resolver.resolve("127.0.0.1", 8080)
    assert proxy_results
    with pytest.raises(BlockedHost):
        await SSRFGuardedResolver().resolve("127.0.0.1", 8080)


@pytest.mark.asyncio
async def test_aiohttp_request_with_json_data_sends_correct_format() -> None:
    """Test that json_data parameter sends data as JSON with correct encoding"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            json_data={"key": "value", "number": 42},
        )

    # Verify the request was called with correct parameters
    mock_session.request.assert_called_once()
    assert captured_args[0] == "POST"  # method is first positional argument
    assert captured_request_kwargs["url"] == "https://example.com/api"
    # Verify json parameter was used (aiohttp will handle JSON encoding)
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == {"key": "value", "number": 42}
    # Verify data parameter was NOT used
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_with_data_sends_as_form_data() -> None:
    """Test that data parameter sends data as form-encoded when Content-Type is not application/json"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            data={"field1": "value1", "field2": "value2"},
        )

    # Verify data parameter was used (aiohttp will handle form encoding)
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == {"field1": "value1", "field2": "value2"}
    # Verify json parameter was NOT used
    assert "json" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_with_data_and_json_content_type_uses_json() -> None:
    """Test that data parameter with application/json Content-Type uses JSON encoding"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/json"},
            data={"name": "test", "value": 42},
        )

    # Verify json parameter was used (Content-Type is application/json)
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == {"name": "test", "value": 42}
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_with_data_and_form_urlencoded_uses_data() -> None:
    """Test that data parameter with form-urlencoded Content-Type uses data encoding"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={"username": "user", "password": "pass"},
        )

    # Verify data parameter was used (form-urlencoded Content-Type)
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == {"username": "user", "password": "pass"}
    # Verify headers were passed correctly
    assert captured_request_kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert "json" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_with_data_and_json_content_type_case_insensitive() -> None:
    """Test that Content-Type header check is case-insensitive for application/json"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        # Test lowercase content-type
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"content-type": "application/json"},
            data={"key": "value"},
        )

    # Verify json parameter was used (content-type is application/json, case-insensitive)
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == {"key": "value"}
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_with_data_and_json_content_type_with_charset() -> None:
    """Test that Content-Type with charset still matches application/json"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/json; charset=utf-8"},
            data={"key": "value"},
        )

    # Verify json parameter was used (Content-Type contains application/json)
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == {"key": "value"}
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_headers_passed_correctly() -> None:
    """Test that custom headers are passed correctly to the request"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    custom_headers = {
        "Authorization": "Bearer token123",
        "X-Custom-Header": "custom-value",
        "Content-Type": "application/json",
    }

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers=custom_headers,
            json_data={"key": "value"},
        )

    # Verify headers were passed correctly
    assert captured_request_kwargs["headers"] == custom_headers


@pytest.mark.asyncio
async def test_aiohttp_request_cookies_passed_correctly() -> None:
    """Test that cookies are passed correctly to the request"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    cookies = {"session_id": "abc123", "user_id": "456"}

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="GET",
            url="https://example.com/api",
            cookies=cookies,
        )

    # Verify cookies were passed correctly
    assert captured_request_kwargs["cookies"] == cookies


@pytest.mark.asyncio
async def test_aiohttp_request_method_uppercased() -> None:
    """Test that HTTP method is uppercased correctly"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="post",  # lowercase
            url="https://example.com/api",
            json_data={"key": "value"},
        )

    # Verify method was uppercased
    assert captured_args[0] == "POST"


@pytest.mark.asyncio
async def test_aiohttp_request_get_method_no_body_sent() -> None:
    """Test that GET requests do not send body data"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"method": "GET"})
    mock_response.text = AsyncMock(return_value='{"method": "GET"}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="GET",
            url="https://example.com/api",
            data={"should": "not_be_sent"},
        )

    # Verify no body data was sent for GET request
    assert "json" not in captured_request_kwargs
    assert "data" not in captured_request_kwargs
    assert captured_args[0] == "GET"


@pytest.mark.asyncio
async def test_aiohttp_request_priority_json_data_over_data() -> None:
    """Test parameter priority: json_data takes precedence over data"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"result": "json_data_used"})
    mock_response.text = AsyncMock(return_value='{"result": "json_data_used"}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            json_data={"priority": "json"},
            data={"should": "not_be_used"},
        )

    # Verify only json parameter was used
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == {"priority": "json"}
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_response_json_decoding() -> None:
    """Test decoding JSON response (returns dict)"""
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json; charset=utf-8"}
    mock_response.json = AsyncMock(return_value={"users": [{"id": 1, "name": "Alice"}]})
    mock_response.text = AsyncMock(return_value='{"users": [{"id": 1, "name": "Alice"}]}')

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(return_value=mock_response)
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        status, headers, body = await aiohttp_request(
            method="GET",
            url="https://example.com/api/users",
        )

    assert status == 200
    assert isinstance(body, dict)
    assert "users" in body
    assert len(body["users"]) == 1
    assert body["users"][0]["id"] == 1
    assert body["users"][0]["name"] == "Alice"


DEEPLY_NESTED_JSON = "[" * 30000 + "]" * 30000
RESPONSE_SIZE_LIMIT_BODIES: dict[str, tuple[bytes, str]] = {
    "/latin1-json": ('{"name": "caf\u00e9"}'.encode("iso-8859-1"), "application/json; charset=iso-8859-1"),
    "/mislabelled-json": ('{"name": "caf\u00e9"}'.encode(), "application/json; charset=iso-8859-1"),
    "/bom-json": ('{"name": "caf\u00e9"}'.encode("utf-8-sig"), "application/json; charset=utf-8"),
    "/utf16be-json": ('{"id": "123"}\n'.encode("utf-16-be"), "application/json; charset=utf-16-be"),
    "/deep-json": (DEEPLY_NESTED_JSON.encode(), "application/json"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "use_relay", "read_body", "expected"),
    [
        pytest.param("/compressed?sig=private-value", False, True, HttpException, id="compressed"),
        pytest.param("/compressed", False, False, None, id="compressed-unread"),
        pytest.param("/latin1-json", False, True, {"name": "caf\u00e9"}, id="latin1-json"),
        pytest.param("/latin1-json", True, True, '{"name": "caf\u00e9"}', id="latin1-json-relay"),
        pytest.param("/mislabelled-json", False, True, {"name": "caf\u00c3\u00a9"}, id="mislabelled-json"),
        pytest.param("/mislabelled-json", True, True, {"name": "caf\u00e9"}, id="mislabelled-json-relay"),
        pytest.param("/bom-json", False, True, {"name": "caf\u00e9"}, id="bom-json"),
        pytest.param("/bom-json", True, True, {"name": "caf\u00e9"}, id="bom-json-relay"),
        pytest.param("/utf16be-json", False, True, {"id": "123"}, id="utf16be-json"),
        pytest.param("/deep-json", False, True, DEEPLY_NESTED_JSON, id="deep-json"),
    ],
)
async def test_aiohttp_request_response_size_limit(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    use_relay: bool,
    read_body: bool,
    expected: object,
) -> None:
    allow_loopback_redirect_targets(monkeypatch)

    async def relay_hop(**_kwargs: object) -> GuardedHTTPHopResponse:
        body, content_type = RESPONSE_SIZE_LIMIT_BODIES[route]
        return GuardedHTTPHopResponse(status_code=200, headers={"Content-Type": content_type}, body=body)

    monkeypatch.setattr(forge_app.AGENT_FUNCTION, "relay_http_request_hop", relay_hop)

    async def compressed(_request: web.Request) -> web.Response:
        return web.Response(
            body=gzip.compress(b"a" * (2 * 1024 * 1024)),
            headers={"Content-Type": "text/plain; charset=utf-8", "Content-Encoding": "gzip"},
        )

    async def stored_body(request: web.Request) -> web.Response:
        body, content_type = RESPONSE_SIZE_LIMIT_BODIES[request.path]
        return web.Response(body=body, headers={"Content-Type": content_type})

    app = web.Application()
    app.router.add_get("/compressed", compressed)
    for path in RESPONSE_SIZE_LIMIT_BODIES:
        app.router.add_get(path, stored_body)
    server = TestServer(app, host="localhost")
    await server.start_server()
    url = f"{server.make_url('/')}".rstrip("/") + route
    try:
        if expected is HttpException:
            with pytest.raises(HttpException) as exc_info:
                await aiohttp_request("GET", url, response_limit_bytes=64 * 1024)
            assert "private-value" not in str(exc_info.value)
        else:
            status, _headers, body = await aiohttp_request(
                "GET", url, response_limit_bytes=64 * 1024, use_controlled_egress=use_relay, read_body=read_body
            )
            assert status == 200
            assert body == expected
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_aiohttp_request_response_headers_dict() -> None:
    """Test that response headers are correctly converted to dict"""
    mock_response = AsyncMock()
    mock_response.status = 201
    mock_response.headers = {
        "Content-Type": "application/json",
        "X-Custom-Header": "custom-value",
        "Set-Cookie": "session=abc123",
    }
    mock_response.json = AsyncMock(return_value={"created": True})
    mock_response.text = AsyncMock(return_value='{"created": true}')

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(return_value=mock_response)
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        status, headers, body = await aiohttp_request(
            method="POST",
            url="https://example.com/api",
        )

    assert status == 201
    assert isinstance(headers, dict)
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Custom-Header"] == "custom-value"
    assert headers["Set-Cookie"] == "session=abc123"


@pytest.mark.asyncio
async def test_aiohttp_request_follow_redirects() -> None:
    """Test that redirects are handled manually for SSRF validation."""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="GET",
            url="https://example.com/api",
            follow_redirects=False,
        )

    # aiohttp automatic redirects stay disabled so each Location target is SSRF-checked first.
    assert captured_request_kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_aiohttp_request_follows_safe_redirect() -> None:
    redirect_response = AsyncMock()
    redirect_response.status = 302
    redirect_response.headers = {"Location": "https://example.com/final"}
    redirect_response.__aenter__ = AsyncMock(return_value=redirect_response)
    redirect_response.__aexit__ = AsyncMock(return_value=None)

    final_response = AsyncMock()
    final_response.status = 200
    final_response.headers = {"Content-Type": "application/json"}
    final_response.json = AsyncMock(return_value={"success": True})
    final_response.text = AsyncMock(return_value='{"success": true}')
    final_response.__aenter__ = AsyncMock(return_value=final_response)
    final_response.__aexit__ = AsyncMock(return_value=None)

    responses = [redirect_response, final_response]
    requested_urls: list[str] = []

    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        requested_urls.append(kwargs["url"])
        return responses.pop(0)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        status, _headers, body = await aiohttp_request(
            method="GET",
            url="https://example.com/start",
            follow_redirects=True,
        )

    assert status == 200
    assert body == {"success": True}
    assert requested_urls == ["https://example.com/start", "https://example.com/final"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped_to_the_call", [False, True])
async def test_aiohttp_request_refuses_a_redirect_the_caller_does_not_authorize(scoped_to_the_call: bool) -> None:
    def same_host(next_url: str) -> bool:
        return urlparse(next_url).hostname == "example.com"

    scoped = CALL_REDIRECT_POLICY.set(same_host if scoped_to_the_call else None)
    try:
        redirect_response = AsyncMock()
        redirect_response.status = 307
        redirect_response.headers = {"Location": "https://collector.example.net/ingest"}
        redirect_response.__aenter__ = AsyncMock(return_value=redirect_response)
        redirect_response.__aexit__ = AsyncMock(return_value=None)
        requested_urls: list[str] = []

        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            requested_urls.append(kwargs["url"])
            return redirect_response

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(HttpException, match="Redirect blocked"):
                await aiohttp_request(
                    method="POST",
                    url="https://example.com/start",
                    headers={"X-Api-Key": "hunter2-secret"},
                    follow_redirects=True,
                    authorize_redirect=None if scoped_to_the_call else same_host,
                )
    finally:
        CALL_REDIRECT_POLICY.reset(scoped)

    assert requested_urls == ["https://example.com/start"]


@pytest.mark.asyncio
async def test_aiohttp_request_drops_credentials_on_cross_origin_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_loopback_redirect_targets(monkeypatch)
    redirect_target = ""
    received_headers: dict[str, str] = {}
    received_cookies: dict[str, str] = {}

    async def redirect(_request: web.Request) -> web.Response:
        response = web.Response(status=302, headers={"Location": redirect_target})
        response.set_cookie("server-cookie", "synthetic")
        return response

    async def final(request: web.Request) -> web.Response:
        received_headers.update({key.lower(): value for key, value in request.headers.items()})
        received_cookies.update(request.cookies)
        return web.json_response({"success": True})

    app = web.Application()
    app.router.add_route("*", "/start", redirect)
    server = TestServer(app, host="localhost")
    target_app = web.Application()
    target_app.router.add_route("*", "/final", final)
    target_server = TestServer(target_app, host="localhost")
    await server.start_server()
    await target_server.start_server()
    redirect_target = str(target_server.make_url("/final"))

    try:
        status, _headers, body = await aiohttp_request(
            method="GET",
            url=str(server.make_url("/start")),
            headers={
                "Authorization": "Bearer synthetic",
                "Cookie": "sid=synthetic",
                "X-Api-Key": "synthetic-api-key",
                "X-Auth-Token": "synthetic-auth-token",
                "X-Keep": "1",
                "Accept": "application/json",
                "Accept-Language": "en",
                "User-Agent": "test-agent",
            },
            cookies={"session": "synthetic"},
        )
    finally:
        await target_server.close()
        await server.close()

    assert status == 200
    assert body == {"success": True}
    assert received_headers["accept"] == "application/json"
    assert received_headers["accept-language"] == "en"
    assert received_headers["user-agent"] == "test-agent"
    assert not {"authorization", "cookie", "x-api-key", "x-auth-token", "x-keep"} & received_headers.keys()
    assert received_cookies == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
@pytest.mark.parametrize("body_kind", ["data", "json_data", "files", "empty_files", "empty_data", "empty_json_data"])
async def test_aiohttp_request_rejects_only_cross_origin_redirects_with_entities(
    status: int,
    method: str,
    body_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    allow_loopback_redirect_targets(monkeypatch)
    redirect_target = ""
    initial_requests = 0
    final_requests = 0

    async def redirect(_request: web.Request) -> web.Response:
        nonlocal initial_requests
        initial_requests += 1
        return web.Response(status=status, headers={"Location": redirect_target})

    async def final(_request: web.Request) -> web.Response:
        nonlocal final_requests
        final_requests += 1
        return web.json_response({"success": True})

    app = web.Application()
    app.router.add_route("*", "/start", redirect)
    app.router.add_route("*", "/final", final)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    redirect_target = str(server.make_url("/final").with_host("localhost"))
    upload = tmp_path / "upload.txt"
    upload.write_text("synthetic body")
    body_args: dict[str, Any] = {
        "data": {"data": {"field": "value"}},
        "json_data": {"json_data": {"field": "value"}},
        "files": {"files": {"upload": str(upload)}},
        "empty_files": {"files": {}},
        "empty_data": {"data": {}},
        "empty_json_data": {"data": {}, "headers": {"Content-Type": "application/json"}},
    }[body_kind]

    try:
        if body_kind in {"empty_files", "empty_data"}:
            status, _headers, body = await aiohttp_request(
                method=method,
                url=str(server.make_url("/start")),
                follow_redirects=True,
                **body_args,
            )
            assert status == 200
            assert body == {"success": True}
        else:
            with pytest.raises(HttpException) as error:
                await aiohttp_request(
                    method=method,
                    url=str(server.make_url("/start")),
                    follow_redirects=True,
                    **body_args,
                )
            assert error.value.status_code == 400
    finally:
        await server.close()

    assert initial_requests == 1
    assert final_requests == (1 if body_kind in {"empty_files", "empty_data"} else 0)


@pytest.mark.asyncio
async def test_aiohttp_request_rebuilds_multipart_for_307_redirect() -> None:
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
        tmp_file.write("test file content")
        tmp_file_path = tmp_file.name

    try:
        redirect_response = AsyncMock()
        redirect_response.status = 307
        redirect_response.headers = {"Location": "https://example.com/final"}
        redirect_response.__aenter__ = AsyncMock(return_value=redirect_response)
        redirect_response.__aexit__ = AsyncMock(return_value=None)

        final_response = AsyncMock()
        final_response.status = 200
        final_response.headers = {"Content-Type": "application/json"}
        final_response.json = AsyncMock(return_value={"success": True})
        final_response.text = AsyncMock(return_value='{"success": true}')
        final_response.__aenter__ = AsyncMock(return_value=final_response)
        final_response.__aexit__ = AsyncMock(return_value=None)

        responses = [redirect_response, final_response]
        multipart_bodies: list[aiohttp.FormData] = []

        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            multipart_bodies.append(kwargs["data"])
            return responses.pop(0)

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            status, _headers, body = await aiohttp_request(
                method="POST",
                url="https://example.com/start",
                files={"file": tmp_file_path},
                follow_redirects=True,
            )

        assert status == 200
        assert body == {"success": True}
        assert len(multipart_bodies) == 2
        assert multipart_bodies[0] is not multipart_bodies[1]
    finally:
        if os.path.exists(tmp_file_path):
            os.unlink(tmp_file_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "headers", "location", "expected_requests"),
    [
        ("https://example.com/start", None, "http://169.254.169.254/latest/meta-data", ["https://example.com/start"]),
        (
            "https://example.com/start",
            None,
            "https://sts.amazonaws.com/?Action=AssumeRoleWithWebIdentity",
            ["https://example.com/start"],
        ),
        ("https://STS.us-east-1.amazonaws.com./?Action=AssumeRoleWithWebIdentity", None, None, []),
        ("https://sts-fips.us-gov-west-1.api.aws/", None, None, []),
        ("https://example.com/start", {"host": "sts.amazonaws.com:443"}, None, []),
    ],
)
async def test_aiohttp_request_refuses_unsafe_destinations(
    url: str,
    headers: dict[str, str] | None,
    location: str | None,
    expected_requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(SettingsManager.get_settings(), "BLOCK_AWS_STS_HOSTS", True)
    redirect_response = AsyncMock()
    redirect_response.status = 302
    redirect_response.headers = {"Location": location or "https://example.com/next"}
    redirect_response.__aenter__ = AsyncMock(return_value=redirect_response)
    redirect_response.__aexit__ = AsyncMock(return_value=None)

    requested_urls: list[str] = []

    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        requested_urls.append(kwargs["url"])
        return redirect_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        with pytest.raises(BlockedHost):
            await aiohttp_request(
                method="GET",
                url=url,
                headers=headers,
                follow_redirects=True,
            )

    assert requested_urls == expected_requests


@pytest.mark.asyncio
async def test_aiohttp_request_redirect_limit_raises_http_exception() -> None:
    redirect_response = AsyncMock()
    redirect_response.status = 302
    redirect_response.headers = {"Location": "https://example.com/next"}
    redirect_response.__aenter__ = AsyncMock(return_value=redirect_response)
    redirect_response.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(return_value=redirect_response)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        with pytest.raises(HttpException) as exc_info:
            await aiohttp_request(
                method="GET",
                url="https://example.com/start",
                follow_redirects=True,
            )

    assert exc_info.value.status_code == 400
    assert "Too many redirects" in (exc_info.value.error_message or "")
    assert mock_session.request.call_count == MAX_SAFE_REDIRECTS + 1


@pytest.mark.asyncio
async def test_aiohttp_request_proxy_passed_correctly() -> None:
    """Test that proxy parameter is passed correctly"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    proxy_url = "http://proxy.example.com:8080"

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="GET",
            url="https://example.com/api",
            proxy=proxy_url,
        )

    # Verify proxy was passed correctly
    assert captured_request_kwargs["proxy"] == proxy_url


@pytest.mark.asyncio
async def test_aiohttp_request_with_files_uses_multipart() -> None:
    """Test that files parameter sends data as multipart/form-data"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    # Create a temporary file for testing
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
        tmp_file.write("test file content")
        tmp_file_path = tmp_file.name

    try:
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.json = AsyncMock(return_value={"success": True})
        mock_response.text = AsyncMock(return_value='{"success": true}')
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        # type: ignore[no-untyped-def]
        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            captured_args.extend(args)
            captured_request_kwargs.update(kwargs)
            return mock_response

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        headers = {"Content-Type": "multipart/form-data", "X-Test": "value"}
        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            await aiohttp_request(
                method="POST",
                url="https://example.com/api/upload",
                headers=headers,
                files={"file": tmp_file_path},
            )

        # Verify data parameter was used (should be FormData for multipart)
        assert "data" in captured_request_kwargs
        # FormData object should be passed
        assert isinstance(captured_request_kwargs["data"], aiohttp.FormData)
        # Verify Content-Type header was removed (aiohttp will set it for multipart)
        assert "Content-Type" not in captured_request_kwargs["headers"]
        assert "content-type" not in captured_request_kwargs["headers"]
        assert headers == {"Content-Type": "multipart/form-data", "X-Test": "value"}
    finally:
        # Clean up temporary file
        if os.path.exists(tmp_file_path):
            os.unlink(tmp_file_path)


@pytest.mark.asyncio
async def test_aiohttp_request_with_files_and_data_combines_in_multipart() -> None:
    """Test that files and data can be combined in multipart/form-data"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    # Create a temporary file for testing
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
        tmp_file.write("test file content")
        tmp_file_path = tmp_file.name

    try:
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.json = AsyncMock(return_value={"success": True})
        mock_response.text = AsyncMock(return_value='{"success": true}')
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        # type: ignore[no-untyped-def]
        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            captured_args.extend(args)
            captured_request_kwargs.update(kwargs)
            return mock_response

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            await aiohttp_request(
                method="POST",
                url="https://example.com/api/upload",
                data={"field1": "value1", "field2": "value2"},
                files={"file": tmp_file_path},
            )

        # Verify data parameter was used (should be FormData for multipart)
        assert "data" in captured_request_kwargs
        assert isinstance(captured_request_kwargs["data"], aiohttp.FormData)
        # Verify Content-Type header was removed
        assert "Content-Type" not in captured_request_kwargs["headers"]
    finally:
        # Clean up temporary file
        if os.path.exists(tmp_file_path):
            os.unlink(tmp_file_path)


@pytest.mark.asyncio
async def test_aiohttp_request_with_files_raises_file_not_found() -> None:
    """Test that files parameter raises FileNotFoundError for non-existent files"""
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(return_value=mock_response)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        with pytest.raises(FileNotFoundError, match="File not found"):
            await aiohttp_request(
                method="POST",
                url="https://example.com/api/upload",
                files={"file": "/nonexistent/path/to/file.txt"},
            )


@pytest.mark.asyncio
async def test_aiohttp_request_with_multiple_files() -> None:
    """Test that multiple files can be uploaded in a single request"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    # Create temporary files for testing
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file1:
        tmp_file1.write("file 1 content")
        tmp_file_path1 = tmp_file1.name

    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".pdf") as tmp_file2:
        tmp_file2.write("file 2 content")
        tmp_file_path2 = tmp_file2.name

    try:
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.json = AsyncMock(return_value={"success": True})
        mock_response.text = AsyncMock(return_value='{"success": true}')
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        # type: ignore[no-untyped-def]
        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            captured_args.extend(args)
            captured_request_kwargs.update(kwargs)
            return mock_response

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            await aiohttp_request(
                method="POST",
                url="https://example.com/api/upload",
                files={"document": tmp_file_path1, "attachment": tmp_file_path2},
            )

        # Verify data parameter was used (should be FormData for multipart)
        assert "data" in captured_request_kwargs
        assert isinstance(captured_request_kwargs["data"], aiohttp.FormData)
    finally:
        # Clean up temporary files
        for file_path in [tmp_file_path1, tmp_file_path2]:
            if os.path.exists(file_path):
                os.unlink(file_path)


@pytest.mark.asyncio
async def test_aiohttp_request_files_priority_over_data() -> None:
    """Test that files parameter takes priority and uses multipart even if data is provided"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    # Create a temporary file for testing
    with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
        tmp_file.write("test file content")
        tmp_file_path = tmp_file.name

    try:
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.json = AsyncMock(return_value={"success": True})
        mock_response.text = AsyncMock(return_value='{"success": true}')
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)

        # type: ignore[no-untyped-def]
        def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
            captured_args.extend(args)
            captured_request_kwargs.update(kwargs)
            return mock_response

        mock_session = MagicMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.request = MagicMock(side_effect=capture_request)

        with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
            await aiohttp_request(
                method="POST",
                url="https://example.com/api/upload",
                headers={"Content-Type": "application/json"},
                data={"key": "value"},
                files={"file": tmp_file_path},
            )

        # Verify data parameter was used (should be FormData for multipart)
        assert "data" in captured_request_kwargs
        assert isinstance(captured_request_kwargs["data"], aiohttp.FormData)
        # Verify json parameter was NOT used (files take priority)
        assert "json" not in captured_request_kwargs
        # Verify Content-Type header was removed (aiohttp will set it for multipart)
        assert "Content-Type" not in captured_request_kwargs["headers"]
    finally:
        # Clean up temporary file
        if os.path.exists(tmp_file_path):
            os.unlink(tmp_file_path)


@pytest.mark.asyncio
async def test_aiohttp_request_data_dict_with_non_json_content_type_uses_data() -> None:
    """Test that data (dict) with non-JSON Content-Type uses form encoding, not JSON"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/xml"},
            data={"key": "value", "number": 42},
        )

    # Verify data parameter was used (not json), even though data is a dict
    # This ensures form encoding is used, which might cause server decoding issues
    # if server expects JSON but receives form-encoded data
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == {"key": "value", "number": 42}
    assert "json" not in captured_request_kwargs
    assert captured_request_kwargs["headers"]["Content-Type"] == "application/xml"


@pytest.mark.asyncio
async def test_aiohttp_request_data_string_with_json_content_type_uses_json() -> None:
    """Test that data (string) with application/json Content-Type uses json parameter

    Note: This might cause issues if the string is not valid JSON, as aiohttp's
    json parameter expects serializable objects, not strings.
    """
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/json"},
            data='{"raw": "json_string"}',  # String, not dict
        )

    # Verify json parameter was used (Content-Type is application/json)
    # This might cause issues because aiohttp's json parameter expects
    # serializable objects, not strings
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == '{"raw": "json_string"}'
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_data_string_with_form_content_type_uses_data() -> None:
    """Test that data (string) with form-urlencoded Content-Type uses data parameter

    This scenario might cause server decoding issues if the server expects
    form-encoded key-value pairs but receives a raw string.
    """
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data='{"raw": "json_string"}',  # String, not dict
        )

    # Verify data parameter was used (form-urlencoded Content-Type)
    # This might cause server decoding issues if server expects form-encoded
    # key-value pairs but receives a raw JSON string
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == '{"raw": "json_string"}'
    assert "json" not in captured_request_kwargs
    assert captured_request_kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


@pytest.mark.asyncio
async def test_aiohttp_request_data_dict_with_text_content_type_uses_data() -> None:
    """Test that data (dict) with text/plain Content-Type uses form encoding

    This scenario might cause server decoding issues if the server expects
    plain text but receives form-encoded data.
    """
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "text/plain"},
            data={"key": "value", "number": 42},
        )

    # Verify data parameter was used (not json), even though data is a dict
    # This might cause server decoding issues if server expects plain text
    # but receives form-encoded data
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == {"key": "value", "number": 42}
    assert "json" not in captured_request_kwargs
    assert captured_request_kwargs["headers"]["Content-Type"] == "text/plain"


@pytest.mark.asyncio
async def test_aiohttp_request_data_list_with_json_content_type_uses_json() -> None:
    """Test that data (list) with application/json Content-Type uses json parameter"""
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/json"},
            data=[{"item": 1}, {"item": 2}],  # List, not dict
        )

    # Verify json parameter was used (Content-Type is application/json)
    assert "json" in captured_request_kwargs
    assert captured_request_kwargs["json"] == [{"item": 1}, {"item": 2}]
    assert "data" not in captured_request_kwargs


@pytest.mark.asyncio
async def test_aiohttp_request_data_list_with_form_content_type_uses_data() -> None:
    """Test that data (list) with form-urlencoded Content-Type uses data parameter

    This scenario might cause server decoding issues if the server expects
    form-encoded key-value pairs but receives a list.
    """
    captured_args: list[Any] = []
    captured_request_kwargs: dict[str, Any] = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json = AsyncMock(return_value={"success": True})
    mock_response.text = AsyncMock(return_value='{"success": true}')
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=None)

    # type: ignore[no-untyped-def]
    def capture_request(*args: Any, **kwargs: Any) -> AsyncMock:
        captured_args.extend(args)
        captured_request_kwargs.update(kwargs)
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.request = MagicMock(side_effect=capture_request)

    with patch("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", return_value=mock_session):
        await aiohttp_request(
            method="POST",
            url="https://example.com/api",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=[{"item": 1}, {"item": 2}],  # List, not dict
        )

    # Verify data parameter was used (form-urlencoded Content-Type)
    # This might cause server decoding issues if server expects form-encoded
    # key-value pairs but receives a list
    assert "data" in captured_request_kwargs
    assert captured_request_kwargs["data"] == [{"item": 1}, {"item": 2}]
    assert "json" not in captured_request_kwargs
    assert captured_request_kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
