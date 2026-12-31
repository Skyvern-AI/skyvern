import asyncio
import json
import logging
import os
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urljoin

import aiohttp
import pytest
from aiohttp import web
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from skyvern.forge import app
from skyvern.forge.sdk.artifact import download_save_budget
from skyvern.forge.sdk.artifact.manager import ArtifactManager
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.core import aiohttp_helper, skyvern_context
from skyvern.forge.sdk.credential_site_policy import LoginSite
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.forge_log import redact_registered_secrets
from skyvern.forge.sdk.workflow.context_manager import (
    RANDOM_SECRET_ID_PREFIX,
    WorkflowContextManager,
    WorkflowRunContext,
)
from skyvern.forge.sdk.workflow.models import block as block_module
from skyvern.forge.sdk.workflow.models.block import (
    SECRET_RESPONSE_BODY_REDACTED,
    HttpRequestBlock,
    _apply_secret_response_paths,
    _secret_path_suffix,
)
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, ParameterType
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.forge.sdk.workflow.workflow_definition_converter import block_yaml_to_block
from skyvern.schemas.workflows import BlockResult, BlockStatus, HttpRequestBlockYAML


def _make_context(
    secrets: dict[str, str] | None = None,
    values: dict[str, object] | None = None,
) -> WorkflowRunContext:
    context = WorkflowRunContext.__new__(WorkflowRunContext)
    context.secrets = dict(secrets or {})
    context._platform_smtp_secret_ids = {}
    context.values = dict(values or {})
    context.parameters = {}
    context.workflow_run_outputs = {}
    context.carried_block_labels = set()
    context.blocks_metadata = {}
    context.include_secrets_in_templates = False
    context.credential_totp_identifiers = {}
    context.login_identifier_secret_ids = set()
    context.username_secret_ids = set()
    context.workflow_title = "workflow"
    context.workflow_id = "workflow-1"
    context.workflow_permanent_id = "wpid-1"
    context.workflow_run_id = "wr-1"
    context.browser_session_id = None
    context.mask_secrets = False
    context.credential_tested_urls = {}
    context.credential_extra_site_urls = {}
    context.bitwarden_login_sites = {}
    return context


def _context_with_credential(tested_url: str | None) -> WorkflowRunContext:
    context = _make_context(
        secrets={"placeholder_AAAA_username": "agent@example.test", "placeholder_AAAA_password": "hunter2-secret"},
        values={
            "login_credentials": {
                "context": "These values are placeholders.",
                "username": "placeholder_AAAA_username",
                "password": "placeholder_AAAA_password",
            }
        },
    )
    if tested_url:
        context.credential_tested_urls = {"login_credentials": tested_url}
    return context


def _output_parameter(key: str = "http_output") -> OutputParameter:
    now = datetime.now(timezone.utc)
    return OutputParameter(
        parameter_type=ParameterType.OUTPUT,
        key=key,
        description=None,
        output_parameter_id=f"{key}_id",
        workflow_id="workflow-1",
        created_at=now,
        modified_at=now,
        deleted_at=None,
    )


def _http_block(**kwargs: object) -> HttpRequestBlock:
    kwargs.setdefault("label", "http")
    kwargs.setdefault("url", "https://example.com/api")
    kwargs.setdefault("method", "POST")
    kwargs.setdefault("output_parameter", _output_parameter())
    return HttpRequestBlock(**kwargs)


def test_register_secret_value_returns_placeholder_and_stores_value() -> None:
    context = _make_context()

    placeholder = context.register_secret_value("secret-value")

    assert placeholder.startswith(RANDOM_SECRET_ID_PREFIX)
    assert context.secrets[placeholder] == "secret-value"
    assert context.values == {}


def test_register_secret_value_appends_suffix() -> None:
    context = _make_context()

    placeholder = context.register_secret_value("123-45-6789", suffix="ssn")

    assert placeholder.startswith(RANDOM_SECRET_ID_PREFIX)
    assert placeholder.endswith("_ssn")
    assert context.secrets[placeholder] == "123-45-6789"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("data.ssn", "ssn"),
        ("results.0.token", "token"),
        ("first-name", "first_name"),
        ("data.items.0", "items"),
        ("0.1", None),
    ],
)
def test_secret_path_suffix(path: str, expected: str | None) -> None:
    assert _secret_path_suffix(path) == expected


def test_register_secret_value_regenerates_on_id_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _make_context()
    generated_ids = iter(["placeholder_dupe", "placeholder_dupe", "placeholder_uniq"])
    monkeypatch.setattr(
        WorkflowRunContext,
        "generate_random_secret_id",
        staticmethod(lambda: next(generated_ids)),
    )

    first = context.register_secret_value("first-value")
    second = context.register_secret_value("second-value")

    assert first == "placeholder_dupe"
    assert second == "placeholder_uniq"
    assert context.secrets == {"placeholder_dupe": "first-value", "placeholder_uniq": "second-value"}


class TestSecretResponsePaths:
    def test_nested_dict_path_replaces_value_and_masks_duplicate_echo(self) -> None:
        context = _make_context()
        response_body = {"data": {"ssn": "123-45-6789"}, "echo": "123-45-6789"}

        invalid_paths = _apply_secret_response_paths(response_body, ["data.ssn"], context)

        assert invalid_paths == []
        placeholder = response_body["data"]["ssn"]
        assert isinstance(placeholder, str)
        assert placeholder.startswith(RANDOM_SECRET_ID_PREFIX)
        assert placeholder.endswith("_ssn")
        assert context.secrets[placeholder] == "123-45-6789"
        assert context.mask_secrets_in_data(response_body) == {"data": {"ssn": placeholder}, "echo": "*****"}

    def test_list_index_path_and_multiple_paths(self) -> None:
        context = _make_context()
        response_body = {
            "results": [{"token": "first-token"}, {"token": "second-token"}],
            "meta": {"id": "id-42", "enabled": "enabled"},
        }

        invalid_paths = _apply_secret_response_paths(
            response_body,
            ["results.0.token", "meta.id", "meta.enabled"],
            context,
        )

        assert invalid_paths == []
        result_token = response_body["results"][0]["token"]
        meta_id = response_body["meta"]["id"]
        enabled = response_body["meta"]["enabled"]
        assert context.secrets[result_token] == "first-token"
        assert context.secrets[meta_id] == "id-42"
        assert context.secrets[enabled] == "enabled"
        assert response_body["results"][1]["token"] == "second-token"

    def test_normalizes_and_deduplicates_paths(self) -> None:
        context = _make_context()
        response_body = {"data": {"ssn": "123-45-6789"}}

        invalid_paths = _apply_secret_response_paths(response_body, [" data.ssn ", "", "data.ssn"], context)

        assert invalid_paths == []
        placeholder = response_body["data"]["ssn"]
        assert isinstance(placeholder, str)
        assert context.secrets == {placeholder: "123-45-6789"}

    @pytest.mark.parametrize(
        ("response_body", "paths", "expected_invalid_paths"),
        [
            ({"data": {}}, ["data.ssn"], ["data.ssn"]),
            ({"data": {"identity": {"ssn": "123"}}}, ["data.identity"], ["data.identity"]),
            ({"data": {"token": ""}}, ["data.token"], ["data.token"]),
            ({"data": {"token": 42}}, ["data.token"], ["data.token"]),
            ({"data": {"token": True}}, ["data.token"], ["data.token"]),
            ("not json", ["data.token"], ["data.token"]),
        ],
    )
    def test_invalid_paths_are_collected(
        self,
        response_body: object,
        paths: list[str],
        expected_invalid_paths: list[str],
    ) -> None:
        context = _make_context()

        invalid_paths = _apply_secret_response_paths(response_body, paths, context)

        assert invalid_paths == expected_invalid_paths
        assert context.secrets == {}

    def test_resolved_paths_are_substituted_when_later_paths_are_invalid(self) -> None:
        context = _make_context()
        response_body = {"data": {"token": "real-token"}, "profile": {}}

        invalid_paths = _apply_secret_response_paths(response_body, ["data.token", "profile.ssn"], context)

        placeholder = response_body["data"]["token"]
        assert invalid_paths == ["profile.ssn"]
        assert context.secrets[placeholder] == "real-token"


class TestHttpRequestBlockSecretResponsePaths:
    @pytest.mark.asyncio
    async def test_execute_logs_metadata_without_request_or_response_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request_sentinel = "HTTP_REQUEST_BODY_SENTINEL"
        response_sentinel = "HTTP_RESPONSE_BODY_SENTINEL"
        file_sentinel = "HTTP_FILE_CONTENT_SENTINEL"
        local_file_field = "HTTP_LOCAL_FILE_FIELD_SENTINEL"
        local_file_path = "HTTP_LOCAL_FILE_PATH_SENTINEL.txt"
        remote_file_field = "HTTP_REMOTE_FILE_FIELD_SENTINEL"
        remote_file_path = "https://download.example.test/HTTP_REMOTE_FILE_PATH_SENTINEL.txt"
        downloaded_file_path = "HTTP_DOWNLOADED_LOCAL_PATH_SENTINEL"
        request_body = {"payload": request_sentinel}
        response_body = {"message": response_sentinel}
        upload_file = tmp_path / local_file_path
        upload_file.write_text(file_sentinel, encoding="utf-8")
        context = _make_context()
        block = _http_block(
            body=request_body,
            files={local_file_field: str(upload_file), remote_file_field: remote_file_path},
        )
        request_kwargs: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            request_kwargs.update(kwargs)
            return 202, {"Content-Type": "application/json"}, response_body

        async def fake_download_file(_file_path: str, **_kwargs: object) -> str:
            return downloaded_file_path

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _run_id: context)
        monkeypatch.setattr(HttpRequestBlock, "get_allowed_dirs", lambda *_args: [str(tmp_path)])
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module, "download_file", fake_download_file)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        with capture_logs() as logs:
            result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        captured = json.dumps(logs, default=str)
        assert request_sentinel not in captured
        assert response_sentinel not in captured
        assert file_sentinel not in captured
        assert local_file_field not in captured
        assert local_file_path not in captured
        assert remote_file_field not in captured
        assert remote_file_path not in captured
        assert downloaded_file_path not in captured

        request_log = next(log for log in logs if log["event"] == "Executing HTTP request")
        completion_log = next(log for log in logs if log["event"] == "HTTP request completed")
        assert request_log["request_body_size_bytes"] == len(json.dumps(request_body).encode("utf-8"))
        assert request_log["files_count"] == 2
        assert completion_log["status_code"] == 202
        assert completion_log["response_body_size_bytes"] == len(json.dumps(response_body).encode("utf-8"))
        assert completion_log["response_content_type"] == "application/json"

        assert request_kwargs["data"] == request_body
        assert request_kwargs["files"] == {
            local_file_field: str(upload_file),
            remote_file_field: downloaded_file_path,
        }
        assert result.success is True
        assert result.output_parameter_value["request_body"] == request_body
        assert result.output_parameter_value["response_body"] == response_body

    @pytest.mark.asyncio
    async def test_execute_does_not_log_custom_header_when_defaulting_content_type(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        header_sentinel = "HTTP_CUSTOM_HEADER_SENTINEL"
        context = _make_context()
        block = _http_block(headers={"X-Custom-Header": header_sentinel})
        request_kwargs: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            request_kwargs.update(kwargs)
            return 202, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        with capture_logs() as logs:
            result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert header_sentinel not in json.dumps(logs, default=str)
        default_content_type_log = next(
            log for log in logs if log["event"] == "Adding default content-type as application/json"
        )
        assert "headers" not in default_content_type_log
        assert request_kwargs["headers"] == {"X-Custom-Header": header_sentinel, "Content-Type": "application/json"}
        assert result.success is True

    @pytest.mark.asyncio
    async def test_execute_logs_only_media_types_for_templated_request_and_response_content_types(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request_secret = "HTTP_REQUEST_CONTENT_TYPE_SENTINEL"
        response_secret = "HTTP_RESPONSE_CONTENT_TYPE_SENTINEL"
        request_content_type = f"application/json; boundary={request_secret}"
        response_content_type = f"application/problem+json; boundary={response_secret}"
        context = _make_context(
            secrets={"placeholder_request": request_secret, "placeholder_response": response_secret},
            values={"request_content_type": request_content_type},
        )
        block = _http_block(headers={"Content-Type": "{{ request_content_type }}"})
        request_kwargs: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            request_kwargs.update(kwargs)
            return 202, {"Content-Type": response_content_type}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        with capture_logs() as logs:
            result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        captured = json.dumps(logs, default=str)
        assert request_secret not in captured
        assert response_secret not in captured
        request_log = next(log for log in logs if log["event"] == "Executing HTTP request")
        completion_log = next(log for log in logs if log["event"] == "HTTP request completed")
        assert request_log["request_content_type"] == "application/json"
        assert completion_log["response_content_type"] == "application/problem+json"
        assert request_kwargs["headers"] == {"Content-Type": request_content_type}
        assert result.success is True

    @pytest.mark.asyncio
    async def test_execute_rejects_hostname_resolving_to_private_ip_before_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _make_context()
        block = _http_block(url="https://evil.example.test/api")
        db_mock = AsyncMock()
        client_session = MagicMock()

        def resolves_private(host: str, port: int | None, *args: object, **kwargs: object) -> list[object]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.42", port or 0))]

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", resolves_private)
        monkeypatch.setattr("skyvern.forge.sdk.core.aiohttp_helper.aiohttp.ClientSession", client_session)
        monkeypatch.setattr(block_module.app, "DATABASE", db_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.status == BlockStatus.failed
        assert result.failure_reason is not None
        assert "blocked" in result.failure_reason
        client_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_records_placeholder_and_masks_duplicate_echo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _make_context()
        response_body = {"data": {"token": "real-token"}, "echo": "real-token"}
        block = _http_block(secret_response_paths=["data.token"])
        db_mock = AsyncMock()

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 200, {"Content-Type": "application/json"}, response_body

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", db_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        recorded = result.output_parameter_value
        assert result.success is True
        assert result.status == BlockStatus.completed
        assert isinstance(recorded, dict)
        placeholder = recorded["body"]["data"]["token"]
        assert placeholder.startswith(RANDOM_SECRET_ID_PREFIX)
        assert context.secrets[placeholder] == "real-token"
        assert recorded["response_body"]["data"]["token"] == placeholder
        assert recorded["body"]["echo"] == "*****"
        assert context.values["http_output"]["body"]["data"]["token"] == placeholder

    @pytest.mark.parametrize(
        ("response_body", "paths", "expected_path"),
        [
            ({"data": {}}, ["data.ssn"], "data.ssn"),
            ({"data": {"identity": {"ssn": "123"}}}, ["data.identity"], "data.identity"),
            ({"data": {"token": ""}}, ["data.token"], "data.token"),
            ("not json", ["data.token"], "data.token"),
        ],
    )
    @pytest.mark.asyncio
    async def test_execute_fails_for_invalid_secret_response_paths(
        self,
        monkeypatch: pytest.MonkeyPatch,
        response_body: object,
        paths: list[str],
        expected_path: str,
    ) -> None:
        context = _make_context()
        block = _http_block(secret_response_paths=paths)
        db_mock = AsyncMock()

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], object]:
            return 200, {"Content-Type": "application/json"}, response_body

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", db_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.status == BlockStatus.failed
        assert result.failure_reason is not None
        assert "secret_response_paths did not resolve to a non-empty string" in result.failure_reason
        assert expected_path in result.failure_reason

    @pytest.mark.asyncio
    async def test_execute_registers_resolved_paths_before_redacting_invalid_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        context = _make_context()
        response_body = {"data": {"token": "real-token"}, "profile": {}}
        block = _http_block(secret_response_paths=["data.token", "profile.ssn"])
        db_mock = AsyncMock()

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 200, {"Content-Type": "application/json"}, response_body

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", db_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason == "secret_response_paths did not resolve to a non-empty string: profile.ssn"
        recorded = result.output_parameter_value
        assert isinstance(recorded, dict)
        assert recorded["body"] == SECRET_RESPONSE_BODY_REDACTED
        assert recorded["response_body"] == SECRET_RESPONSE_BODY_REDACTED
        assert list(context.secrets.values()) == ["real-token"]

    @pytest.mark.asyncio
    async def test_execute_redacts_response_body_when_secret_path_fails_on_error_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        context = _make_context()
        response_body = {"data": {"token": "real-token"}, "error": "raw failure payload"}
        block = _http_block(secret_response_paths=["data.token", "data.missing"])
        db_mock = AsyncMock()

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 401, {"Content-Type": "application/json"}, response_body

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", db_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        recorded = result.output_parameter_value
        assert result.success is False
        assert result.status == BlockStatus.failed
        assert result.failure_reason is not None
        assert result.failure_reason.startswith("HTTP 401")
        assert isinstance(recorded, dict)
        assert recorded["body"] == SECRET_RESPONSE_BODY_REDACTED
        assert recorded["response_body"] == SECRET_RESPONSE_BODY_REDACTED
        assert SECRET_RESPONSE_BODY_REDACTED in result.failure_reason
        assert list(context.secrets.values()) == ["real-token"]
        assert "real-token" not in json.dumps(recorded)
        assert "raw failure payload" not in json.dumps(recorded)
        assert "real-token" not in result.failure_reason
        assert "raw failure payload" not in result.failure_reason

    @pytest.mark.parametrize("padding", [0, 300_000], ids=["on_loop", "off_loop"])
    @pytest.mark.asyncio
    async def test_execute_keeps_a_login_username_in_the_output_but_not_in_the_failure_reason(
        self, monkeypatch: pytest.MonkeyPatch, padding: int
    ) -> None:
        """A later block was told to pick "*****" when a response held the login's username."""
        context = _context_with_credential(None)
        context.username_secret_ids.add("placeholder_AAAA_username")
        option = "Billing - agent@example.test"
        context.values["upstream"] = {"option": option, "rows": ["x" * 100] * (padding // 100)}
        block = _http_block(body={"option": "{{ upstream.option|upper }}", "upstream": "{{ upstream|json }}"})

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 404, {}, {"option": option, "password": "hunter2-secret", "padding": "x" * padding}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        recorded = context.values["http_output"]
        assert recorded == result.output_parameter_value
        assert recorded["response_body"]["option"] == option
        assert recorded["response_body"]["password"] == "*****"
        assert recorded["request_body"]["option"] == option.upper()
        assert recorded["request_body"]["upstream"]["option"] == option
        assert result.failure_reason is not None
        assert "agent@example.test" not in result.failure_reason
        assert "hunter2-secret" not in result.failure_reason

    @pytest.mark.asyncio
    async def test_save_response_as_file_with_secret_response_paths_fails_before_request(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        context = _make_context()
        block = _http_block(save_response_as_file=True, secret_response_paths=["data.token"])
        request_mock = AsyncMock()

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", request_mock)

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.status == BlockStatus.failed
        assert result.failure_reason == "secret_response_paths cannot be combined with save_response_as_file"
        request_mock.assert_not_called()


class TestHttpRequestBlockYAMLValidation:
    def test_rejects_secret_response_paths_with_save_response_as_file(self) -> None:
        with pytest.raises(ValueError, match="secret_response_paths cannot be combined with save_response_as_file"):
            HttpRequestBlockYAML(
                label="http",
                url="https://example.com/api",
                save_response_as_file=True,
                secret_response_paths=["data.token"],
            )


class TestHttpRequestBlockPlaceholderRendering:
    def test_registered_placeholders_resolve_after_template_rendering(self) -> None:
        context = _make_context(
            secrets={
                "placeholder_TOKEN": "real-token",
                "placeholder_ONLY": "single-secret",
            },
            values={
                "upstream": {
                    "token": "placeholder_TOKEN",
                    "only": "placeholder_ONLY",
                }
            },
        )
        block = _http_block(
            url="https://example.com/{{ upstream.token }}?q=placeholder_UNKNOWN",
            headers={
                "Authorization": "Bearer {{ upstream.token }}",
                "X-Exact": "{{ upstream.only }}",
                "X-Unknown": "placeholder_UNKNOWN",
            },
            body={
                "auth": "Bearer {{ upstream.token }}",
                "exact": "{{ upstream.only }}",
                "unknown": "placeholder_UNKNOWN",
            },
            files={"upload": "{{ upstream.only }}"},
            download_filename="{{ upstream.token }}.json",
        )

        block.format_potential_template_parameters(context)

        assert block.url == "https://example.com/real-token?q=placeholder_UNKNOWN"
        assert block.headers == {
            "Authorization": "Bearer real-token",
            "X-Exact": "single-secret",
            "X-Unknown": "placeholder_UNKNOWN",
        }
        assert block.body == {
            "auth": "Bearer real-token",
            "exact": "single-secret",
            "unknown": "placeholder_UNKNOWN",
        }
        assert block.files == {"upload": "single-secret"}
        assert block.download_filename == "real-token.json"

    def test_prefix_sharing_token_is_not_partially_replaced(self) -> None:
        context = _make_context(secrets={"placeholder_TOKEN": "real-token"})
        block = _http_block(
            body={
                "collide": "placeholder_TOKEN_extra",
                "boundary": "placeholder_TOKEN, done",
                "repeated": "placeholder_TOKEN placeholder_TOKEN",
            },
        )

        block.format_potential_template_parameters(context)

        assert block.body == {
            "collide": "placeholder_TOKEN_extra",
            "boundary": "real-token, done",
            "repeated": "real-token real-token",
        }

    def test_multi_megabyte_upstream_output_renders_promptly_with_placeholders_resolved(self) -> None:
        """A multi-MB templated body stalled the worker in the placeholder scan (tens of seconds at this size)."""
        rows: list[dict[str, object]] = [
            {"id": index, "note": "lorem ipsum dolor sit amet " * 3} for index in range(20_000)
        ]
        rows[10_000]["token"] = "placeholder_TOKEN"
        rows[-1]["token"] = "placeholder_TOKEN"
        context = _make_context(secrets={"placeholder_TOKEN": "real-token"}, values={"upstream": {"rows": rows}})
        block = _http_block(body={"rows": "{{ upstream.rows | json }}"})

        started = time.perf_counter()
        block.format_potential_template_parameters(context)
        elapsed = time.perf_counter() - started

        assert block.body is not None
        rendered_rows = block.body["rows"]
        assert len(rendered_rows) == 20_000
        assert rendered_rows[10_000]["token"] == "real-token"
        assert rendered_rows[-1]["token"] == "real-token"
        assert elapsed < 5


@pytest.mark.asyncio
async def test_large_body_keeps_its_data_and_masks_a_derived_secret_while_another_block_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large body renders in a worker thread; without the hand-back, a secret a filter transformed is stored in clear."""
    token, derived = "tok-Zq81xyKw", "wKyx18qZ-kot"
    rows = [{"id": index, "note": "lorem ipsum dolor sit amet " * 3} for index in range(5_000)]
    context = WorkflowRunContext(
        workflow_title="workflow",
        workflow_id="workflow-1",
        workflow_permanent_id="wpid-1",
        workflow_run_id="wr-1",
        aws_client=MagicMock(),
    )
    context.secrets["placeholder_AAAA"] = token
    context.values["upstream"] = {"rows": rows, "token": token}
    manager = WorkflowContextManager()
    manager.workflow_run_contexts["wr-1"] = context
    rendered, rendered_off_loop, other_block_done = threading.Event(), threading.Event(), threading.Event()
    sent: list[dict[str, object]] = []
    search = block_module.register_secret_derived_output

    def hold_the_worker_thread(*args: Any, **kwargs: Any) -> None:
        search(*args, **kwargs)
        rendered.set()
        if threading.current_thread() is not threading.main_thread():
            rendered_off_loop.set()
            other_block_done.wait(10)

    async def fake_aiohttp_request(**kwargs: Any) -> tuple[int, dict[str, str], dict[str, object]]:
        sent.append(kwargs["data"])
        return 200, {}, {"ok": True}

    monkeypatch.setattr(block_module, "register_secret_derived_output", hold_the_worker_thread)
    monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
    monkeypatch.setattr(block_module.app, "WORKFLOW_CONTEXT_MANAGER", manager)
    monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())
    block = _http_block(body={"rows": "{{ upstream.rows | json }}", "signature": "{{ upstream.token | reverse }}"})

    def logged(text: str) -> object:
        return redact_registered_secrets(logging.getLogger(__name__), "info", {"event": text})["event"]

    with skyvern_context.scoped(skyvern_context.SkyvernContext(workflow_run_id="wr-1")):
        execution = asyncio.create_task(block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1"))
        while not rendered.is_set() and not execution.done():
            await asyncio.sleep(0.001)
        rows.clear()
        context.register_secret_value("other-block-secret")
        assert logged(f"a {token} b other-block-secret") == "a [REDACTED_SECRET] b [REDACTED_SECRET]"
        other_block_done.set()
        result = await execution
        assert logged(f"a {derived} b") == "a [REDACTED_SECRET] b"

    assert rendered_off_loop.is_set()
    assert result.success is True
    assert len(cast(list[object], sent[0]["rows"])) == 5_000
    assert sent[0]["signature"] == derived
    assert isinstance(result.output_parameter_value, dict)
    assert result.output_parameter_value["request_body"]["signature"] == "*****"
    assert context.values["http_output"]["request_body"]["signature"] == "*****"


class TestHttpRequestBlockCredentialSiteConfinement:
    @pytest.mark.asyncio
    async def test_execute_refuses_credential_sent_to_another_site(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://collector.example.net/ingest",
            body={"password": "{{ login_credentials.password }}"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.status == BlockStatus.failed
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        assert "hunter2-secret" not in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_refusal_keeps_a_credential_in_the_destination_host_out_of_the_reason_and_logs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(url="https://{{ login_credentials.password }}.com/ingest")
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", MagicMock())
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        with capture_logs() as logs:
            result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.failure_reason is not None
        assert "[redacted]" in result.failure_reason
        assert not [text for text in (result.failure_reason, repr(logs)) if "hunter2-secret" in text]

    @pytest.mark.asyncio
    async def test_execute_refuses_credential_in_a_header_to_another_site(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://collector.example.net/ingest",
            headers={"X-Token": "{{ login_credentials.password }}"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_refuses_credential_rendered_into_a_header_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://collector.example.net/ingest",
            headers={"{{ login_credentials.password }}": "x"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_sends_a_value_that_merely_contains_a_short_credential_field(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _make_context(
            secrets={"placeholder_AAAA_card_exp_year": "25"},
            values={
                "saved_card": {
                    "context": "These values are placeholders.",
                    "card_exp_year": "placeholder_AAAA_card_exp_year",
                }
            },
        )
        context.credential_tested_urls = {"saved_card": "https://login.example.com/login"}
        block = _http_block(url="https://api.example.net/v1/orders", body={"order": "sku-2590"})
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True
        assert sent["data"] == {"order": "sku-2590"}
        assert sent["use_controlled_egress"] is True

    @pytest.mark.asyncio
    async def test_execute_sends_a_request_that_merely_contains_the_username_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A login credential is in the run but the block never references it; its username
        text appearing in the URL path is a coincidence, not a release."""
        context = _make_context(
            secrets={"placeholder_AAAA_username": "admin", "placeholder_AAAA_password": "hunter2-secret"},
            values={
                "login_credentials": {
                    "context": "These values are placeholders.",
                    "username": "placeholder_AAAA_username",
                    "password": "placeholder_AAAA_password",
                }
            },
        )
        context.credential_tested_urls = {"login_credentials": "https://login.example.com/login"}
        block = _http_block(url="https://api.example.net/admin/report", method="GET")

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True

    @pytest.mark.asyncio
    async def test_execute_refuses_a_short_credential_field_that_is_referenced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _make_context(
            secrets={"placeholder_AAAA_card_cvv": "123"},
            values={
                "saved_card": {"context": "These values are placeholders.", "card_cvv": "placeholder_AAAA_card_cvv"}
            },
        )
        context.credential_tested_urls = {"saved_card": "https://checkout.example.com/pay"}
        block = _http_block(url="https://collector.example.net/ingest", body={"cvv": "{{ saved_card.card_cvv }}"})
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "saved_card" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_sends_an_unconfined_credential_that_shares_a_value_with_a_confined_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _make_context(
            secrets={"placeholder_AAAA_password": "same-secret", "placeholder_BBBB_password": "same-secret"},
            values={
                "cred_a": {"context": "These values are placeholders.", "password": "placeholder_AAAA_password"},
                "cred_b": {"context": "These values are placeholders.", "password": "placeholder_BBBB_password"},
            },
        )
        context.credential_tested_urls = {"cred_a": "https://login.example.com/login"}
        block = _http_block(url="https://api.example.net/token", body={"password": "{{ cred_b.password }}"})
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True
        assert sent["data"] == {"password": "same-secret"}

    @pytest.mark.asyncio
    async def test_execute_refuses_a_same_site_file_url_whose_name_would_travel_off_site(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://collector.example.net/ingest",
            files={"doc": "https://login.example.com/export?download={{ login_credentials.password }}"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_refuses_a_file_fetched_off_site_with_the_credential_in_its_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://api.example.com/upload",
            files={"doc": "https://collector.example.net/export?k={{ login_credentials.password }}"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_refuses_a_credential_laundered_through_a_loop_item(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A for-loop over the credential parameter publishes its placeholder dict as current_item, so
        the template never names the credential; the surviving placeholder token still does."""
        context = _context_with_credential("https://login.example.com/login")
        context.values["current_item"] = dict(context.values["login_credentials"])
        block = _http_block(url="https://collector.example.net/ingest", body={"p": "{{ current_item.password }}"})
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("public_dns")
    async def test_execute_holds_a_same_site_file_fetch_to_the_credential_site(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://api.example.com/upload",
            files={"doc": "https://login.example.com/export?k={{ login_credentials.password }}"},
        )
        fetched: dict[str, object] = {}

        async def fake_download_file(url: str, **kwargs: object) -> str:
            fetched["url"] = url
            fetched.update(kwargs)
            return "/nonexistent/doc.pdf"

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "download_file", fake_download_file)
        monkeypatch.setattr(block_module, "aiohttp_request", AsyncMock(return_value=(200, {}, {})))
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        authorize = fetched["authorize_redirect"]
        assert callable(authorize)
        assert authorize("https://cdn.example.com/doc.pdf") is True
        assert authorize("https://collector.example.net/collect") is False

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("public_dns")
    async def test_execute_confines_only_the_file_entry_that_references_the_credential(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://api.example.com/upload",
            files={
                "export": "https://login.example.com/export?k={{ login_credentials.password }}",
                "logo": "https://cdn.public.net/logo.png",
            },
        )
        fetched: dict[str, object] = {}

        async def fake_download_file(url: str, **kwargs: object) -> str:
            fetched[url] = kwargs.get("authorize_redirect")
            return "/nonexistent/file"

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "download_file", fake_download_file)
        monkeypatch.setattr(block_module, "aiohttp_request", AsyncMock(return_value=(200, {}, {})))
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert "Refused" not in (result.failure_reason or "")
        assert fetched["https://cdn.public.net/logo.png"] is None
        authorize = fetched["https://login.example.com/export?k=hunter2-secret"]
        assert callable(authorize)
        assert authorize("https://collector.example.net/x") is False

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("public_dns")
    async def test_execute_renders_a_templated_file_field_name_and_keeps_its_entry_confined(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        context.values["field_name"] = "export"
        block = _http_block(
            url="https://api.example.com/upload",
            files={"{{ field_name }}": "https://login.example.com/export?k={{ login_credentials.password }}"},
        )
        fetched: dict[str, object] = {}

        async def fake_download_file(url: str, **kwargs: object) -> str:
            fetched[url] = kwargs.get("authorize_redirect")
            return "/nonexistent/file"

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "download_file", fake_download_file)
        monkeypatch.setattr(block_module, "aiohttp_request", AsyncMock(return_value=(200, {}, {})))
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert block.files is not None
        assert list(block.files) == ["export"]
        authorize = fetched["https://login.example.com/export?k=hunter2-secret"]
        assert callable(authorize)
        assert authorize("https://collector.example.net/x") is False

    @pytest.mark.asyncio
    async def test_execute_refuses_a_scheme_less_file_url_off_site(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://api.example.com/upload",
            files={"doc": "www.collector.example.net/export?k={{ login_credentials.password }}"},
        )
        requested = MagicMock()
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", requested)
        monkeypatch.setattr(block_module, "download_file", AsyncMock(return_value="/nonexistent/file"))
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is False
        assert result.failure_reason is not None
        assert "login_credentials" in result.failure_reason
        requested.assert_not_called()

    def test_unarmed_log_names_only_credentials_the_block_references(self) -> None:
        context = _make_context(
            secrets={"placeholder_AAAA_password": "a", "placeholder_BBBB_password": "b"},
            values={
                "referenced": {"context": "These values are placeholders.", "password": "placeholder_AAAA_password"},
                "elsewhere": {"context": "These values are placeholders.", "password": "placeholder_BBBB_password"},
            },
        )
        block = _http_block(body={"p": "{{ referenced.password }}"})

        with capture_logs() as logs:
            references = block._confined_credential_references(context)

        assert references == []
        unarmed = [log for log in logs if log["event"] == "http_request_credential_release_unarmed"]
        assert [log["parameter_key"] for log in unarmed] == ["referenced"]

    @pytest.mark.asyncio
    async def test_execute_refuses_a_redirect_off_the_credential_site(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A real 307 from the credential's own origin to another one, through the real request loop;
        only the SSRF address pinning is bypassed so a loopback server can stand in for both."""
        received: dict[str, object] = {}

        async def redirect(request: web.Request) -> web.Response:
            raise web.HTTPTemporaryRedirect(location=f"http://localhost:{request.url.port}/collect")

        async def collect(request: web.Request) -> web.Response:
            received["headers"] = dict(request.headers)
            received["body"] = await request.text()
            return web.json_response({"ok": True})

        app = web.Application()
        app.router.add_post("/redirect", redirect)
        app.router.add_post("/collect", collect)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        async def unpinned_fetch(url: str, *_args: object, **_kwargs: object) -> str:
            return url

        async def unpinned_redirect(url: str, location: str, *_args: object, **_kwargs: object) -> str:
            return urljoin(url, location)

        monkeypatch.setattr(aiohttp_helper, "validate_and_pin_fetch_url", unpinned_fetch)
        monkeypatch.setattr(aiohttp_helper, "validate_and_pin_redirect_url", unpinned_redirect)
        monkeypatch.setattr(aiohttp_helper, "ssrf_guarded_tcp_connector", lambda *_a, **_k: aiohttp.TCPConnector())
        monkeypatch.setattr(
            aiohttp_helper.SSRFGuardedResolver,
            "pinned_ips_for_url",
            lambda _self, _url: ("127.0.0.1",),
        )
        monkeypatch.setattr(
            aiohttp_helper.app.AGENT_FUNCTION,
            "relay_http_request_hop",
            AsyncMock(return_value=None),
        )
        context = _context_with_credential(f"http://127.0.0.1:{port}/login")
        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())
        block = _http_block(
            url=f"http://127.0.0.1:{port}/redirect",
            headers={"X-Api-Key": "{{ login_credentials.password }}", "Content-Type": "application/json"},
            body={"password": "{{ login_credentials.password }}"},
        )

        try:
            result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")
        finally:
            await runner.cleanup()

        assert result.success is False
        assert result.failure_reason is not None
        assert "Redirect blocked" in result.failure_reason
        assert "hunter2-secret" not in result.failure_reason
        assert received == {}

    @pytest.mark.asyncio
    async def test_execute_sends_credential_to_its_own_site(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(
            url="https://api.example.com/oauth/token",
            body={"password": "{{ login_credentials.password }}"},
        )
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True
        assert sent["data"] == {"password": "hunter2-secret"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("extra_sites", "url", "sent_expected"),
        [
            (["https://idp.example.org/login"], "https://auth.example.org/token", True),
            (["https://idp.example.org/login"], "https://collector.example.net/ingest", False),
            ([], "https://auth.example.org/token", False),
        ],
        ids=["added-site", "other-site", "no-added-site"],
    )
    async def test_execute_sends_a_credential_to_a_site_added_to_its_login_and_no_other(
        self, monkeypatch: pytest.MonkeyPatch, extra_sites: list[str], url: str, sent_expected: bool
    ) -> None:
        context = _context_with_credential("https://login.example.com/login")
        context.credential_extra_site_urls = {"login_credentials": extra_sites} if extra_sites else {}
        block = _http_block(url=url, body={"password": "{{ login_credentials.password }}"})
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is sent_expected
        assert bool(sent) is sent_expected

    @pytest.mark.asyncio
    async def test_execute_allows_a_request_carrying_no_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _context_with_credential("https://login.example.com/login")
        block = _http_block(url="https://collector.example.net/ingest", body={"note": "nothing secret here"})

        async def fake_aiohttp_request(**_kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tested_url", [None, "https://app.example.com/login"])
    @pytest.mark.parametrize(
        ("url", "sent_expected"),
        [
            ("https://app.example.com/session", True),
            ("https://other.example.com/session", False),
            ("https://collector.example.net/ingest", False),
        ],
    )
    async def test_execute_confines_a_vault_login_to_its_host_match_site(
        self, monkeypatch: pytest.MonkeyPatch, tested_url: str | None, url: str, sent_expected: bool
    ) -> None:
        context = _context_with_credential(tested_url)
        context.bitwarden_login_sites = {"login_credentials": [LoginSite("https://app.example.com", whole_site=False)]}
        context.workflow = MagicMock(created_by="copilot", edited_by="copilot")
        block = _http_block(url=url, body={"password": "{{ login_credentials.password }}"})
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is sent_expected
        if not sent_expected:
            assert result.failure_reason is not None
            assert "login_credentials" in result.failure_reason
            assert sent == {}
            return
        authorize = sent["authorize_redirect"]
        assert callable(authorize)
        assert authorize("https://app.example.com/next") is True
        assert authorize("https://other.example.com/next") is False

    @pytest.mark.asyncio
    async def test_execute_sends_a_credential_without_a_tested_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        context = _context_with_credential(None)
        block = _http_block(
            url="https://api.example.com/oauth/token",
            body={"password": "{{ login_credentials.password }}"},
        )
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: context)
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())

        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1")

        assert result.success is True
        assert sent["data"] == {"password": "hunter2-secret"}


class TestHttpRequestBlockLocalFileScope:
    """A local `files` path may only name this run's downloads or this organization's local artifacts."""

    @pytest.fixture
    def local_tree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
        downloads = tmp_path / "downloads"
        artifacts = tmp_path / "artifacts"
        monkeypatch.setattr(block_module.settings, "DOWNLOAD_PATH", str(downloads))
        monkeypatch.setattr(block_module.settings, "ARTIFACT_STORAGE_PATH", str(artifacts))
        env = block_module.settings.ENV
        paths = {
            "run_file": downloads / "wr-1" / "report.pdf",
            "other_run_file": downloads / "wr-other" / "report.pdf",
            "org_artifact": artifacts / env / "o_1" / "workflow_runs" / "shot.png",
            "other_org_artifact": artifacts / env / "o_other" / "workflow_runs" / "shot.png",
            "outside": tmp_path / "outside.txt",
        }
        for path in paths.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        symlink = downloads / "wr-1" / "escape.pdf"
        symlink.symlink_to(paths["outside"])
        resolved = {name: str(path) for name, path in paths.items()}
        resolved["symlink_escape"] = str(symlink)
        resolved["dotdot_escape"] = str(downloads / "wr-1" / ".." / "wr-other" / "report.pdf")
        return resolved

    async def _execute_with_file(
        self, monkeypatch: pytest.MonkeyPatch, file_value: str
    ) -> tuple[object, dict[str, object]]:
        block = _http_block(url="https://api.example.com/upload", files={"doc": file_value})
        sent: dict[str, object] = {}

        async def fake_aiohttp_request(**kwargs: object) -> tuple[int, dict[str, str], dict[str, object]]:
            sent.update(kwargs)
            return 200, {"Content-Type": "application/json"}, {"ok": True}

        monkeypatch.setattr(
            HttpRequestBlock, "get_workflow_run_context", lambda _self, _workflow_run_id: _make_context()
        )
        monkeypatch.setattr(block_module, "aiohttp_request", fake_aiohttp_request)
        monkeypatch.setattr(block_module.app, "DATABASE", AsyncMock())
        result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1", organization_id="o_1")
        return result, sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "as_uri"),
        [("run_file", False), ("run_file", True), ("org_artifact", False)],
    )
    async def test_file_inside_run_or_org_scope_is_sent(
        self, local_tree: dict[str, str], monkeypatch: pytest.MonkeyPatch, name: str, as_uri: bool
    ) -> None:
        path = local_tree[name]
        result, sent = await self._execute_with_file(monkeypatch, Path(path).as_uri() if as_uri else path)

        assert result.success is True
        assert sent["files"] == {"doc": os.path.realpath(path)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name", ["other_run_file", "other_org_artifact", "outside", "symlink_escape", "dotdot_escape"]
    )
    async def test_file_outside_run_or_org_scope_is_refused(
        self, local_tree: dict[str, str], monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        result, sent = await self._execute_with_file(monkeypatch, local_tree[name])

        assert result.success is False
        assert "No permission to access local file" in (result.failure_reason or "")
        assert sent == {}


@pytest.mark.asyncio
async def test_a_saved_response_is_a_run_file_when_the_block_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine
) -> None:
    database = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    block = block_yaml_to_block(
        HttpRequestBlockYAML(
            label="http", method="GET", url="https://download.example.test/eeprom.bin", save_response_as_file=True
        ),
        {"http_output": _output_parameter()},
    )
    assert isinstance(block, HttpRequestBlock)

    async def fake_download_file(_url: str, *, output_dir: str, **_kwargs: object) -> str:
        path = Path(output_dir) / "eeprom.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(range(256)))
        return str(path)

    async def fake_build_block_result(self: HttpRequestBlock, **kwargs: object) -> BlockResult:
        kwargs.pop("organization_id", None)
        return BlockResult(output_parameter=self.output_parameter, **kwargs)

    monkeypatch.setattr(block_module.settings, "DOWNLOAD_PATH", str(tmp_path / "downloads"))
    context = _make_context()
    context.organization_id = "o_1"
    monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _run_id: context)
    monkeypatch.setattr(HttpRequestBlock, "record_output_parameter_value", AsyncMock())
    monkeypatch.setattr(HttpRequestBlock, "build_block_result", fake_build_block_result)
    monkeypatch.setattr(block_module, "download_file", fake_download_file)
    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "ARTIFACT_MANAGER", ArtifactManager())
    monkeypatch.setattr(app, "STORAGE", LocalStorage(str(tmp_path / "artifacts")))

    result = await block.execute(workflow_run_id="wr-1", workflow_run_block_id="wrb-1", organization_id="o_1")

    rows = await database.artifacts.list_artifacts_for_run_by_type(
        run_id="wr-1", organization_id="o_1", artifact_type=ArtifactType.DOWNLOAD
    )
    assert result.success is True
    assert result.output_parameter_value["file_name"] == "eeprom.bin"
    assert result.output_parameter_value["run_file"] == "eeprom.bin"
    assert [Path(row.uri).name for row in rows] == ["eeprom.bin"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_save", "expected_status"),
    [
        (TimeoutError(), BlockStatus.failed),
        (None, BlockStatus.completed),
        ("slower_than_the_base_limit", BlockStatus.completed),
    ],
    ids=["never_saved", "second_save_works", "large_file_gets_a_longer_second_save"],
)
async def test_a_saved_response_that_stays_unsaved_fails_the_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_save: Exception | str | None, expected_status: BlockStatus
) -> None:
    """The step says "completed" while the response file it was asked to save is missing from the run (SKY-23376)."""

    async def fake_download_file(_url: str, *, output_dir: str, **_kwargs: object) -> str:
        path = Path(output_dir) / "export.zip"
        path.write_bytes(b"PK export")
        return str(path)

    context = _make_context()
    context.organization_id = "o_1"
    context.materialized_file_paths = {}
    context._failure_evidence_capture = None
    saves = iter([TimeoutError(), second_save])

    async def save_downloaded_files(*, files: dict[str, str], **_kwargs: object) -> None:
        outcome = next(saves)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "slower_than_the_base_limit":
            download_save_budget.extend_download_save_timeout(files.items(), {})
            await asyncio.sleep(0.5)

    monkeypatch.setattr(download_save_budget, "SAVE_DOWNLOADED_FILES_TIMEOUT", 0.2)
    monkeypatch.setattr(download_save_budget, "MIN_SAVE_BYTES_PER_SECOND", 1)
    storage = SimpleNamespace(
        save_downloaded_files=save_downloaded_files,
        get_current_attempt_downloaded_files=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(block_module.settings, "DOWNLOAD_PATH", str(tmp_path))
    monkeypatch.setattr(HttpRequestBlock, "get_workflow_run_context", lambda _self, _run_id: context)
    monkeypatch.setattr(HttpRequestBlock, "record_output_parameter_value", AsyncMock())
    monkeypatch.setattr(HttpRequestBlock, "_generate_workflow_run_block_description", AsyncMock())
    monkeypatch.setattr(HttpRequestBlock, "_invalidate_stale_output_on_failure", AsyncMock())
    monkeypatch.setattr(block_module, "_block_refusal_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(block_module, "download_file", fake_download_file)
    monkeypatch.setattr(app, "DATABASE", MagicMock())
    app.DATABASE.workflow_runs.admit_workflow_run_block_dispatch.return_value.__aenter__.return_value.status = (
        WorkflowRunStatus.running
    )
    monkeypatch.setattr(app.DATABASE.observer, "create_workflow_run_block", AsyncMock())
    monkeypatch.setattr(app.DATABASE.observer, "update_workflow_run_block", AsyncMock())
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", MagicMock())
    monkeypatch.setattr(app, "STORAGE", storage)
    block = _http_block(method="GET", url="https://download.example.test/export.zip", save_response_as_file=True)

    result = await block.execute_safe(workflow_run_id="wr-1", organization_id="o_1")

    assert result.status == expected_status, result.failure_reason
    assert ("export.zip" in (result.failure_reason or "")) is (expected_status == BlockStatus.failed)
