import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.core.pipeline.transport import AsyncHttpTransport
from azure.core.rest import HttpRequest
from azure.core.rest._http_response_impl_async import RestAsyncHttpClientTransportResponse
from azure.keyvault.secrets.aio import SecretClient

from skyvern.forge.sdk.api import real_azure
from skyvern.forge.sdk.api.real_azure import RealAsyncAzureVaultClient


class _AsyncVersionIterator:
    def __init__(self, items: list[object]) -> None:
        self._items = list(items)

    def __aiter__(self) -> "_AsyncVersionIterator":
        return self

    async def __anext__(self) -> object:
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class _RaisingVersionIterator:
    def __aiter__(self) -> "_RaisingVersionIterator":
        return self

    async def __anext__(self) -> object:
        raise ResourceNotFoundError("no prior versions")


def _http_error(status_code: int) -> HttpResponseError:
    error = HttpResponseError(f"status {status_code}")
    error.status_code = status_code
    return error


class _FailingVersionIterator:
    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    def __aiter__(self) -> "_FailingVersionIterator":
        return self

    async def __anext__(self) -> object:
        raise _http_error(self._status_code)


class _PartialThenErrorVersionIterator:
    def __init__(self, items: list[object]) -> None:
        self._items = list(items)

    def __aiter__(self) -> "_PartialThenErrorVersionIterator":
        return self

    async def __anext__(self) -> object:
        if self._items:
            return self._items.pop(0)
        raise _http_error(403)


class _PartialThenNotFoundVersionIterator:
    def __init__(self, items: list[object]) -> None:
        self._items = list(items)

    def __aiter__(self) -> "_PartialThenNotFoundVersionIterator":
        return self

    async def __anext__(self) -> object:
        if self._items:
            return self._items.pop(0)
        raise ResourceNotFoundError("versions vanished mid-pagination")


def _secret_client(versions_iterator: object, *, disable_error: Exception | None = None) -> MagicMock:
    secret_client = MagicMock()
    secret_client.list_properties_of_secret_versions = MagicMock(return_value=versions_iterator)
    secret_client.get_deleted_secret = AsyncMock(side_effect=ResourceNotFoundError("secret was never created"))
    secret_client.set_secret = AsyncMock(return_value=SimpleNamespace(name="my-secret"))
    secret_client.update_secret_properties = AsyncMock(side_effect=disable_error)
    secret_client.close = AsyncMock()
    return secret_client


def _vault_client(monkeypatch: pytest.MonkeyPatch, secret_client: MagicMock) -> RealAsyncAzureVaultClient:
    client = RealAsyncAzureVaultClient(credential=AsyncMock())
    monkeypatch.setattr(client, "_get_secret_client", AsyncMock(return_value=secret_client))
    return client


class _ScriptedVaultTransport(AsyncHttpTransport):
    """Answers each request with the next scripted status, repeating the last one; None never answers."""

    def __init__(self, *answers: int | Exception | None) -> None:
        self._answers = answers
        self.request_count = 0

    async def send(self, request: HttpRequest, **_: object) -> RestAsyncHttpClientTransportResponse:
        answer = self._answers[min(self.request_count, len(self._answers) - 1)]
        self.request_count += 1
        if answer is None:
            await asyncio.Event().wait()
        if isinstance(answer, Exception):
            raise answer
        body = json.dumps({"value": "stored-value", "id": "https://vault.vault.azure.net/secrets/my-secret/v1"})
        raw_response = SimpleNamespace(
            status=answer,
            reason="",
            getheaders=lambda: {"Content-Type": "application/json"},
            read=lambda: body.encode() if answer == 200 else b"{}",
        )
        response = RestAsyncHttpClientTransportResponse(request=request, internal_response=raw_response)
        await response.read()
        return response

    async def sleep(self, duration: float) -> None:
        return None

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


def _vault_client_over(
    monkeypatch: pytest.MonkeyPatch, transport: _ScriptedVaultTransport
) -> RealAsyncAzureVaultClient:
    secret_client = SecretClient("https://vault.vault.azure.net", credential=AsyncMock(), transport=transport)
    return _vault_client(monkeypatch, secret_client)


@pytest.mark.asyncio
async def test_get_secret_outlasts_repeated_server_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches a read that gives up after the SDK's own 4 attempts, which fails the run that needs the secret."""
    client = _vault_client_over(monkeypatch, _ScriptedVaultTransport(*[500] * 8, 200))

    assert await client.get_secret("my-secret", "vault") == "stored-value"


@pytest.mark.asyncio
async def test_get_secret_stops_at_its_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches a read with no limit on its total time, which hangs the run when the vault stops answering."""
    monkeypatch.setattr(real_azure, "SECRET_READ_TIMEOUT_SECONDS", 1.0)
    client = _vault_client_over(monkeypatch, _ScriptedVaultTransport(*[500] * 4, None))

    with pytest.raises(HttpResponseError) as exc_info:
        await asyncio.wait_for(client.get_secret("my-secret", "vault"), timeout=5)

    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected_requests"),
    [
        pytest.param(404, 1, id="missing"),
        pytest.param(403, 1, id="forbidden"),
        pytest.param(
            ClientAuthenticationError(response=SimpleNamespace(status_code=503, reason="")), 1, id="sign-in-failed"
        ),
        pytest.param(429, 4, id="throttled"),
        pytest.param(500, 12, id="server-error"),
    ],
)
async def test_get_secret_bounds_requests_by_error(
    monkeypatch: pytest.MonkeyPatch, answer: int | Exception, expected_requests: int
) -> None:
    """Catches repeating a read whose error cannot pass, or sending a throttling vault more than the SDK does."""
    transport = _ScriptedVaultTransport(answer)
    client = _vault_client_over(monkeypatch, transport)

    if answer == 404:
        assert await client.get_secret("my-secret", "vault") is None
    else:
        with pytest.raises(HttpResponseError):
            await client.get_secret("my-secret", "vault")

    assert transport.request_count == expected_requests


@pytest.mark.asyncio
async def test_delete_secret_succeeds_when_secret_is_already_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_client = MagicMock()
    secret_client.delete_secret = AsyncMock(side_effect=ResourceNotFoundError("secret not found"))
    secret_client.close = AsyncMock()
    client = _vault_client(monkeypatch, secret_client)

    result = await client.delete_secret("my-secret", "vault")

    assert result == "my-secret"
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_secret_reraises_failure_other_than_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_client = MagicMock()
    secret_client.delete_secret = AsyncMock(side_effect=ResourceExistsError("secret is being deleted"))
    secret_client.close = AsyncMock()
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(ResourceExistsError):
        await client.delete_secret("my-secret", "vault")

    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_disables_only_preexisting_enabled_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = _secret_client(
        _AsyncVersionIterator(
            [
                SimpleNamespace(version="v-enabled", enabled=True),
                SimpleNamespace(version="v-unset", enabled=None),  # enabled is not False -> still readable
                SimpleNamespace(version="v-disabled", enabled=False),  # already disabled -> skip
                SimpleNamespace(version=None, enabled=True),  # no version id -> skip
            ]
        )
    )
    client = _vault_client(monkeypatch, secret_client)

    result = await client.create_or_update_secret("my-secret", "new-value", "vault")

    assert result == "my-secret"
    secret_client.set_secret.assert_awaited_once_with("my-secret", "new-value")
    disabled = sorted(sent.args[1] for sent in secret_client.update_secret_properties.await_args_list)
    assert disabled == ["v-enabled", "v-unset"]
    for sent in secret_client.update_secret_properties.await_args_list:
        assert sent.kwargs == {"enabled": False}
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_snapshots_versions_before_writing_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_order: list[str] = []
    secret_client = _secret_client(_AsyncVersionIterator([SimpleNamespace(version="v-old", enabled=True)]))
    secret_client.set_secret = AsyncMock(
        side_effect=lambda *_: call_order.append("set") or SimpleNamespace(name="my-secret")
    )
    secret_client.update_secret_properties = AsyncMock(side_effect=lambda *a, **k: call_order.append("disable"))
    secret_client.list_properties_of_secret_versions = MagicMock(
        side_effect=lambda *_: (
            call_order.append("list") or _AsyncVersionIterator([SimpleNamespace(version="v-old", enabled=True)])
        )
    )
    client = _vault_client(monkeypatch, secret_client)

    await client.create_or_update_secret("my-secret", "new-value", "vault")

    # The new value must be written before any prior version is disabled, so a mid-write crash never
    # leaves the secret with every version disabled and no readable value.
    assert call_order == ["list", "set", "disable"]


@pytest.mark.asyncio
async def test_create_or_update_secret_fails_when_enumerated_version_cannot_be_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = _secret_client(
        _AsyncVersionIterator([SimpleNamespace(version="v-old", enabled=True)]),
        disable_error=_http_error(403),
    )
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(HttpResponseError, match="status 403"):
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    secret_client.set_secret.assert_awaited_once()
    secret_client.update_secret_properties.assert_awaited_once_with("my-secret", "v-old", enabled=False)
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_handles_missing_prior_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = _secret_client(_RaisingVersionIterator())
    client = _vault_client(monkeypatch, secret_client)

    result = await client.create_or_update_secret("my-secret", "new-value", "vault")

    assert result == "my-secret"
    secret_client.update_secret_properties.assert_not_awaited()
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_recovers_name_deleted_before_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = create_autospec(SecretClient, instance=True)
    deleted = True
    call_order: list[str] = []

    def list_versions(_secret_name: str) -> object:
        call_order.append("list")
        if deleted:
            return _RaisingVersionIterator()
        return _AsyncVersionIterator([SimpleNamespace(version="v-recovered", enabled=True)])

    async def set_secret(secret_name: str, _secret_value: str) -> object:
        call_order.append("set")
        if deleted:
            raise ResourceExistsError("secret is deleted but recoverable")
        return SimpleNamespace(name=secret_name)

    async def recover_secret(_secret_name: str) -> object:
        nonlocal deleted
        call_order.append("recover")
        deleted = False
        return SimpleNamespace()

    async def get_deleted_secret(_secret_name: str) -> object:
        call_order.append("get_deleted")
        return SimpleNamespace(name="my-secret")

    async def disable_version(_secret_name: str, _version: str, *, enabled: bool) -> None:
        assert enabled is False
        call_order.append("disable")

    secret_client.list_properties_of_secret_versions.side_effect = list_versions
    secret_client.set_secret.side_effect = set_secret
    secret_client.get_deleted_secret.side_effect = get_deleted_secret
    secret_client.recover_deleted_secret.side_effect = recover_secret
    secret_client.update_secret_properties.side_effect = disable_version
    client = _vault_client(monkeypatch, secret_client)

    result = await client.create_or_update_secret("my-secret", "new-value", "vault")

    assert result == "my-secret"
    assert call_order == ["list", "get_deleted", "recover", "list", "set", "disable"]
    secret_client.get_deleted_secret.assert_awaited_once_with("my-secret")
    secret_client.recover_deleted_secret.assert_awaited_once_with("my-secret")
    secret_client.update_secret_properties.assert_awaited_once_with("my-secret", "v-recovered", enabled=False)
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_does_not_recover_name_deleted_after_live_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = create_autospec(SecretClient, instance=True)
    secret_client.list_properties_of_secret_versions.return_value = _AsyncVersionIterator(
        [SimpleNamespace(version="v-live", enabled=True)]
    )
    secret_client.set_secret.side_effect = ResourceExistsError("secret was deleted concurrently")
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(ResourceExistsError, match="deleted concurrently"):
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    secret_client.get_deleted_secret.assert_not_awaited()
    secret_client.recover_deleted_secret.assert_not_awaited()
    secret_client.update_secret_properties.assert_not_awaited()
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 500])
async def test_create_or_update_secret_fails_when_version_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    secret_client = _secret_client(_FailingVersionIterator(status_code))
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(HttpResponseError) as exc_info:
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    assert exc_info.value.status_code == status_code
    secret_client.set_secret.assert_not_awaited()
    secret_client.update_secret_properties.assert_not_awaited()
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_fails_when_version_listing_fails_after_partial_enumeration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_client = _secret_client(_PartialThenErrorVersionIterator([SimpleNamespace(version="v-old", enabled=True)]))
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(HttpResponseError):
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    # A failure mid-enumeration must fail the write rather than proceed with a half-built version list
    # that would leave the un-enumerated prior versions enabled and readable.
    secret_client.set_secret.assert_not_awaited()
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_fails_when_versions_disappear_after_partial_enumeration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A not-found *before* any version is enumerated means a brand-new secret (see
    # test_create_or_update_secret_handles_missing_prior_versions). A not-found *after* some versions were
    # enumerated means pagination was interrupted, so the write must fail rather than leave the
    # un-enumerated priors enabled and readable. ResourceNotFoundError subclasses HttpResponseError, so it
    # must be handled by its own gated branch, not swallowed unconditionally.
    secret_client = _secret_client(
        _PartialThenNotFoundVersionIterator([SimpleNamespace(version="v-old", enabled=True)])
    )
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(ResourceNotFoundError):
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    secret_client.set_secret.assert_not_awaited()
    secret_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_or_update_secret_fails_when_auth_error_follows_only_skipped_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first page yields only an already-disabled version (skipped, so `previous_versions` stays empty),
    # then a later page raises 401/403. An empty disable list must not be mistaken for a clean "cannot list
    # at all" auth failure: enumeration started, so the un-enumerated later versions may still be readable.
    secret_client = _secret_client(_PartialThenErrorVersionIterator([SimpleNamespace(version="v-old", enabled=False)]))
    client = _vault_client(monkeypatch, secret_client)

    with pytest.raises(HttpResponseError):
        await client.create_or_update_secret("my-secret", "new-value", "vault")

    secret_client.set_secret.assert_not_awaited()
    secret_client.close.assert_awaited_once()
