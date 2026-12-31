from __future__ import annotations

import io
import json
import re
import sys
import threading
import typing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import psycopg.errors
import pytest
from fastapi import Body, FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import AliasChoices, BaseModel, Field, create_model
from sqlalchemy.exc import OperationalError
from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Receive, Scope, Send

from skyvern import analytics
from skyvern.forge import api_app
from skyvern.forge import app as forge_app
from skyvern.forge import request_logging
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.log_redaction import (
    REDACTED,
    SENSITIVE_FIELDS,
    SENSITIVE_HEADERS,
    is_sensitive_key,
    redact_sensitive_fields,
)
from skyvern.forge.request_logging import (
    _BINARY_PLACEHOLDER,
    _MAX_BODY_LENGTH,
    RequestLoggingMiddleware,
    _client_ip_from_headers,
    _is_loggable_content_type,
    _is_run_payload_endpoint,
    _sanitize_body,
    _sanitize_headers,
    _sanitize_response_body,
    get_request_principal_state,
    integration_platform_from_user_agent,
    log_raw_request_exception,
    log_raw_request_middleware,
    set_request_organization,
)
from skyvern.forge.sdk.core.run_submission_gate import RunSubmissionGate
from skyvern.forge.sdk.routes import ember as ember_routes
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services.org_auth_service import apply_request_org_context


class _NoRequestBodiesAgentFunction(AgentFunction):
    def should_log_request_bodies(self, organization_id: str) -> bool:
        assert organization_id == "o_request_log"
        return False


# ---------------------------------------------------------------------------
# _client_ip_from_headers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", ["/api/v1/users/me/onboarding", "/api/v1/users/me/onboarding/"])
@pytest.mark.parametrize(
    "body", ['{"project_owner":{"professional_email":"owner@example.com"}}', "broken owner@example.com {"]
)
def test_onboarding_bodies_are_opaque_even_when_malformed(method: str, path: str, body: str) -> None:
    request = Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})
    assert _sanitize_body(request, body.encode(), "application/json") == REDACTED
    assert _sanitize_response_body(request, body, "application/json") == REDACTED


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/api/v1/clerk-webhook",
            '{"type":"session.removed","data":{"user":{"email_addresses":[{"email_address":"user@example.com"}]}}}',
        ),
        ("/v1/powerbi/dax-assist/suggest", '{"request":"sales for Jane Doe","query":"EVALUATE Sales"}'),
        ("/api/v1/powerbi/dax-assist/suggest", '{"request":"sales for Jane Doe","query":"EVALUATE Sales"}'),
        ("/v1/powerbi/dax-assist/preview", '{"query":"EVALUATE Sales","rows":[{"Name":"Jane Doe"}]}'),
        ("/api/v1/powerbi/dax-assist/preview/", '{"query":"EVALUATE Sales","rows":[{"Name":"Jane Doe"}]}'),
        ("/api/v1/integrations/actions/run", '{"inputs":{"to":"owner@example.com"},"output":{"text":"Jane Doe"}}'),
    ],
    ids=[
        "identity_provider_webhook",
        "dax_suggest",
        "api_dax_suggest",
        "dax_preview",
        "api_dax_preview",
        "single_action",
    ],
)
def test_sensitive_post_bodies_are_opaque(path: str, body: str) -> None:
    request = Request({"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""})
    assert _sanitize_body(request, body.encode(), "application/json") == REDACTED
    assert _sanitize_response_body(request, body, "application/json") == REDACTED


class _Place(BaseModel):
    country: str


_RunRequest = create_model(
    "_RunRequest",
    workflow_id=(typing.Any, Field(None, validation_alias=AliasChoices("agent_id", "workflow_id"))),
    proxy_location=(_Place | None, None),
    **dict.fromkeys(
        (
            "parameters run_id status run_request prompt items url navigation_payload navigation_goal intention "
            "run_metadata block_labels block_outputs title data_extraction_goal workflow_system_prompt "
            "complete_criterion max_steps browser_session_id msg screenshot_urls payload otp_request_id file_url href "
            "webhook_url image_urls"
        ).split(),
        (typing.Any, None),
    ),
)
_RUN_APP = FastAPI()


@_RUN_APP.post("/run")
async def _start_run(body: _RunRequest, page_size: int = 10) -> None: ...


@_RUN_APP.post(
    "/by-hand",
    openapi_extra={"requestBody": {"content": {"application/json": {"schema": {"properties": {"job_url": {}}}}}}},
)
async def _start_run_by_hand() -> None: ...


@pytest.mark.parametrize(
    ("method", "path", "body", "expected"),
    [
        (
            "POST",
            "/v1/run/workflows",
            '{"workflow_id":"wpid_1","parameters":{"name":"Jane Doe"}}',
            {"workflow_id": "wpid_1", "parameters": REDACTED},
        ),
        (
            "POST",
            "/v1/run/workflows/",
            '{"run_id":"wr_1","status":"queued","run_request":{"parameters":{"dob":"1990-01-01"},"prompt":"p"}}',
            {"run_id": "wr_1", "status": "queued", "run_request": {"parameters": REDACTED, "prompt": REDACTED}},
        ),
        (
            "POST",
            "/api/v1/workflow_run_groups",
            '{"items":[{"parameters":{"ssn":"123-45-6789"}}],"workflow_id":"wpid_1"}',
            {"items": [{"parameters": REDACTED}], "workflow_id": "wpid_1"},
        ),
        (
            "POST",
            "/api/v1/tasks",
            '{"url":"https://h.invalid","navigation_payload":{"zip":"94105"},"navigation_goal":"apply as Jane"}',
            {"url": "https://h.invalid", "navigation_payload": REDACTED, "navigation_goal": REDACTED},
        ),
        (
            "PUT",
            "/v1/workflows/wpid_1/schedules/ws_1",
            '{"detail":"Missing schedule parameters for workflow wpid_1","parameters":{"a":"b"}}',
            (
                {"parameters": REDACTED, "other_fields": 1},
                {"detail": "Missing schedule parameters for workflow wpid_1", "parameters": REDACTED},
            ),
        ),
        (
            "POST",
            "/v1/run/agents",
            '{"agent_id":"wpid_1","undeclared":1}',
            ({"agent_id": "wpid_1", "other_fields": 1}, {"agent_id": "wpid_1", "undeclared": REDACTED}),
        ),
        (
            "POST",
            "/v1/run/tasks",
            '{"url":"https://h.invalid/p?email=jane%40x.invalid#f","intention":"type 94105","run_metadata":{"k":"v"}}',
            {"url": "https://h.invalid/p?[query:email]", "intention": REDACTED, "run_metadata": REDACTED},
        ),
        ("POST", "/v1/run/tasks", "prompt=apply as Jane Doe", REDACTED),
        ("POST", "/v1/run/tasks", '{"items":' * 5000 + "1" + "}" * 5000, REDACTED),
        ("POST", "/v1/run/tasks", '{"n":' + "1" * 5000 + "}", REDACTED),
        (
            "POST",
            "/v1/run/workflows/blocks",
            '{"workflow_id":"wpid_1","block_labels":["b1"],"block_outputs":{"upstream":"sample"}}',
            {"workflow_id": "wpid_1", "block_labels": ["b1"], "block_outputs": REDACTED},
        ),
        (
            "POST",
            "/api/v1/tasks",
            '{"title":"sample","data_extraction_goal":"sample","workflow_system_prompt":"sample",'
            '"complete_criterion":"sample","max_steps":5,"browser_session_id":"sample","msg":"sample"}',
            {
                "title": REDACTED,
                "data_extraction_goal": REDACTED,
                "workflow_system_prompt": REDACTED,
                "complete_criterion": REDACTED,
                "max_steps": 5,
                "browser_session_id": REDACTED,
                "msg": REDACTED,
            },
        ),
        (
            "POST",
            "/v1/run/tasks",
            '{"detail":[{"type":"dict_type","loc":["body","parameters"],"msg":"Input should be a valid dictionary",'
            '"input":"apply as sample","ctx":{"error":"sample"}},{"loc":["body","items",0,"sample"]},'
            '{"loc":["body","proxy_location","country"]},{"loc":["query","page_size"]},{"loc":["job_url"]}]}',
            (
                {"other_fields": 1},
                {
                    "detail": [
                        {
                            "type": "dict_type",
                            "loc": ["body", "parameters"],
                            "msg": "Input should be a valid dictionary",
                            "input": REDACTED,
                            "ctx": REDACTED,
                        },
                        {"loc": ["body", "items", 0, REDACTED]},
                        {"loc": ["body", "proxy_location", "country"]},
                        {"loc": ["query", "page_size"]},
                        {"loc": ["job_url"]},
                    ]
                },
            ),
        ),
        (
            "POST",
            "/v1/run/workflows",
            '{"run_id":"wr_1","screenshot_urls":["https://h.invalid/s.png?X-Amz-Signature=sample"]}',
            {"run_id": "wr_1", "screenshot_urls": ["https://h.invalid/s.png?[query:X-Amz-Signature]"]},
        ),
        ("POST", "/v1/run/workflows", '{"parameters":{"ssn":"sample"},"parameters":null}', {"parameters": None}),
        ("POST", "/v1/run/workflows", '["sample",{"items":["sample"]}]', [REDACTED, {"items": [REDACTED]}]),
        *(
            (
                "POST",
                path,
                '{"run_id":"wr_1","payload":"{\\"ssn\\":\\"sample\\"}"}',
                {"run_id": "wr_1", "payload": REDACTED},
            )
            for path in (
                "/v1/sdk/run_action",
                "/v1/workflows/wpid_1/run",
                "/v1/workflows/runs/wr_1/retry",
                "/api/v1/workflows/runs/wr_1/continue",
                "/v1/scripts/s_1/run",
                "/v1/runs/wr_1/retry_webhook",
                "/v1/internal/runs/wr_1/test-webhook",
                "/api/v1/prompts/summarize-output",
                "/v1/otp-bound/run/tasks",
                "/v1/otp-bound/run/agents/",
                "/api/v1/otp-bound/tasks",
                "/api/v2/otp-bound/tasks/",
                "/api/v1/otp-bound/workflows/wpid_1/run",
                "/v1/otp-bound/workflows/runs/wr_1/retry",
                "/v1/agents/wpid_1/validate",
                "/v1/desktop-machines/dm_1/workflow-runs",
                "/v1/prompts/improve",
                "/v1/scripts/s_1/review",
            )
        ),
        (
            "POST",
            "/v1/otp-bound/run/tasks",
            '{"url":"https://h.invalid/p?email=jane%40x.invalid","otp_request_id":"sample","prompt":"sample"}',
            {"url": "https://h.invalid/p?[query:email]", "otp_request_id": REDACTED, "prompt": REDACTED},
        ),
        (
            "POST",
            "/v1/workflows",
            '{"title":"t","parameters":{"name":"Jane Doe"}}',
            {"title": REDACTED, "parameters": REDACTED},
        ),
        ("PUT", "/api/v1/workflows/wpid_1", '{"title":"sample"}', {"title": REDACTED}),
        (
            "POST",
            "/v1/run/tasks",
            '{"file_url":"https://h.invalid/p?sig=sample","file_url":"https://h.invalid/p","href":"/p?sig=sample",'
            '"webhook_url":"sample","image_urls":["data:text/plain,sample"]}',
            {
                "file_url": "https://h.invalid/p",
                "href": "/p?[query:sig]",
                "webhook_url": REDACTED,
                "image_urls": [REDACTED],
            },
        ),
        (
            "POST",
            "/v1/run/tasks",
            '{"items":[{"detail":{"message":"Browser closed","input":"sample"}}]}',
            (
                {"items": [{"other_fields": 1}]},
                {"items": [{"detail": {"message": "Browser closed", "input": REDACTED}}]},
            ),
        ),
    ],
)
def test_run_route_bodies_blank_run_values(method: str, path: str, body: str, expected: object) -> None:
    request = _make_request(method, path)
    request.scope["app"] = _RUN_APP
    # A pair when the text as a request holds a name that no route declares: a request only counts it.
    sent, answered = expected if isinstance(expected, tuple) else (expected, expected)
    for sanitized, wanted in (
        (_sanitize_body(request, body.encode(), "application/json"), sent),
        (_sanitize_response_body(request, body, "application/json"), answered),
    ):
        assert (sanitized if wanted == REDACTED else json.loads(sanitized)) == wanted
        assert "sample" not in sanitized


class TestClientIpFromHeaders:
    def test_extracts_first_hop_from_x_forwarded_for(self) -> None:
        headers = {"x-forwarded-for": "203.0.113.10, 10.0.0.1"}
        assert _client_ip_from_headers(headers) == "203.0.113.10"

    def test_extracts_single_ip_without_proxy_chain(self) -> None:
        headers = {"x-forwarded-for": "198.51.100.2"}
        assert _client_ip_from_headers(headers) == "198.51.100.2"

    @pytest.mark.parametrize("headers", [{}, {"x-forwarded-for": ""}])
    def test_missing_or_empty_header_returns_none(self, headers: dict[str, str]) -> None:
        assert _client_ip_from_headers(headers) is None


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        ("Zapier", "zapier"),
        ("zApIeR/1.0", "zapier"),
        ("curl/8.0 (Zapier/1.0)", "zapier"),
        ("zapier-evil", "other"),
        ("n8n", "n8n"),
        ("N8N/1.0", "n8n"),
        ("not-n8n", "other"),
        ("curl/8.0 build-xn8nq", "other"),
        ("make.com", "make"),
        ("Make/production", "make"),
        ("Integromat", "make"),
        ("Workato", "workato"),
        ("wOrKaTo/1.0", "workato"),
        ("not-workato", "other"),
        ("Mozilla/5.0", "other"),
        ("Power Automate", "other"),
        ("Pipedream", "other"),
        (None, None),
        ("  ", None),
    ],
)
def test_integration_platform_from_user_agent(user_agent: str | None, expected: str | None) -> None:
    assert integration_platform_from_user_agent(user_agent) == expected


# ---------------------------------------------------------------------------
# is_sensitive_key — documents exactly which field names are redacted
# ---------------------------------------------------------------------------


class TestIsSensitiveKey:
    """These tests serve as living documentation of the redaction rules.

    If you need to add or remove a field, update ``SENSITIVE_FIELDS`` in
    ``log_redaction.py`` and add a corresponding test case here.
    """

    @pytest.mark.parametrize(
        "key",
        [
            "password",
            "Password",
            "PASSWORD",
            "secret",
            "token",
            "api_key",
            "apikey",
            "api-key",
            "credential",
            "access_key",
            "private_key",
            "auth",
            "authorization",
            "secret_key",
            "totp",
            "TOTP",
            "otp",
            "one_time_code",
            "one_time_password",
            "mfa_code",
            # Credential headers — also classified by SENSITIVE_HEADERS, so they must
            # be masked when the same dict arrives as a log kwarg instead.
            "cookie",
            "Cookie",
            "x-api-key",
            "X-Api-Key",
            "X-Copilot-Credential-Recovery-Token",
            "X-Ember-Credential-Recovery-Token",
            "credential_recovery_token",
            "resume_token",
            "inbound_token",
            # Whole header dicts, masked wholesale because their inner key names are
            # caller-chosen and therefore unmatchable.
            "extra_http_headers",
            "cdp_connect_headers",
            # One-time codes
            "cached_totp",
            # OAuth credentials
            "client_secret",
            "access_token",
            "refresh_token",
            # Payment-provider payer details and webhook signatures
            "billing_details",
            "payment_method_details",
            "receipt_email",
            "Stripe-Signature",
        ],
    )
    def test_sensitive_keys_are_redacted(self, key: str) -> None:
        assert is_sensitive_key(key) is True, f"Expected '{key}' to be sensitive"

    @pytest.mark.parametrize("key", [200, None, 3.5, ("a",)])
    def test_non_string_keys_are_not_sensitive(self, key: object) -> None:
        # Reached with arbitrary structlog kwargs; raising here kills the log call.
        assert is_sensitive_key(key) is False

    def test_every_credential_header_is_also_a_sensitive_field(self) -> None:
        assert SENSITIVE_HEADERS <= SENSITIVE_FIELDS

    @pytest.mark.parametrize(
        "key",
        [
            # Suffixed IDs / metadata — should NOT be redacted
            "credential_id",
            "credential_type",
            "token_type",
            "token_count",
            "access_key_id",
            # Pagination cursors
            "next_token",
            "page_token",
            "cursor_token",
            # Author / authentication metadata
            "author",
            "authenticated",
            "authenticated_at",
            "authorization_url",
            "auth_method",
            # Other safe fields
            "secret_name",
            "password_updated_at",
            "api_key_id",
        ],
    )
    def test_non_sensitive_keys_are_preserved(self, key: str) -> None:
        assert is_sensitive_key(key) is False, f"Expected '{key}' to NOT be sensitive"


# ---------------------------------------------------------------------------
# redact_sensitive_fields
# ---------------------------------------------------------------------------


class TestRedactSensitiveFields:
    def test_redacts_password(self) -> None:
        data = {"username": "alice", "password": "secret123"}
        result = redact_sensitive_fields(data)
        assert result["username"] == "alice"
        assert result["password"] == REDACTED

    def test_redacts_nested_keys(self) -> None:
        data = {"user": {"api_key": "key123", "name": "bob"}}
        result = redact_sensitive_fields(data)
        assert result["user"]["api_key"] == REDACTED
        assert result["user"]["name"] == "bob"

    def test_redacts_in_lists(self) -> None:
        data = [{"token": "abc"}, {"name": "ok"}]
        result = redact_sensitive_fields(data)
        assert result[0]["token"] == REDACTED
        assert result[1]["name"] == "ok"

    def test_redacts_various_sensitive_keys(self) -> None:
        data = {
            "access_key": "a",
            "private_key": "b",
            "credential": "c",
            "secret": "d",
            "apikey": "e",
            "api-key": "f",
            "api_key": "g",
            "Authorization": "h",
        }
        result = redact_sensitive_fields(data)
        for key in data:
            assert result[key] == REDACTED, f"Expected {key} to be redacted"

    def test_redacts_totp_and_otp_fields(self) -> None:
        data = {
            "totp": "123456",
            "otp": "999999",
            "one_time_code": "abc123",
            "one_time_password": "xyz789",
            "mfa_code": "mfa42",
        }
        result = redact_sensitive_fields(data)
        for key in data:
            assert result[key] == REDACTED, f"Expected {key} to be redacted"

    def test_preserves_non_sensitive_suffixed_keys(self) -> None:
        """Fields like credential_id and page_token must NOT be redacted."""
        data = {
            "credential_id": "cred_123",
            "credential_type": "oauth",
            "page_token": "abc",
            "author": "alice",
            "token_count": 42,
        }
        result = redact_sensitive_fields(data)
        assert result == data

    def test_depth_limit_prevents_crash(self) -> None:
        deep: dict = {}
        current = deep
        for _ in range(30):
            current["nested"] = {}
            current = current["nested"]
        current["password"] = "should_not_crash"

        result = redact_sensitive_fields(deep)
        assert result is not None  # should not raise RecursionError

    def test_depth_limit_still_redacts_keys_at_boundary(self) -> None:
        """Sensitive keys at the depth boundary must still be redacted."""
        # depth 0: top dict, depth 1: "level" value, depths 2-20: 19 "next" dicts, depth 21: leaf
        deep: dict = {"level": {}}
        current = deep["level"]
        for _ in range(19):
            current["next"] = {}
            current = current["next"]
        current["password"] = "leak_me"
        current["safe"] = "visible"

        result = redact_sensitive_fields(deep)
        node = result["level"]
        for _ in range(19):
            node = node["next"]
        assert node["password"] == REDACTED
        assert node["safe"] == "visible"

    def test_preserves_non_sensitive_values(self) -> None:
        data = {"status": "ok", "count": 42, "items": [1, 2, 3]}
        result = redact_sensitive_fields(data)
        assert result == data

    def test_redacts_sensitive_fields_inside_serialized_json(self) -> None:
        private_value = "serialized-private-value"
        data = {
            "payload": json.dumps(
                {
                    "private_key": private_value,
                    "items": [{"status": "ok"}, {"api_key": "nested-key"}],
                }
            )
        }

        result = redact_sensitive_fields(data)
        decoded = json.loads(result["payload"])

        assert private_value not in result["payload"]
        assert decoded == {
            "private_key": REDACTED,
            "items": [{"status": "ok"}, {"api_key": REDACTED}],
        }

    def test_metadata_preserved_by_default_and_redacted_only_when_requested(self) -> None:
        payload = {"metadata": {"region": "north", "note": "opaque"}}

        assert redact_sensitive_fields(payload) == payload
        assert redact_sensitive_fields(payload, redact_metadata=True) == {"metadata": REDACTED}

    def test_is_sensitive_key_gates_metadata_behind_flag(self) -> None:
        assert is_sensitive_key("metadata") is False
        assert is_sensitive_key("Metadata", redact_metadata=True) is True
        assert is_sensitive_key("password") is True

    def test_redact_metadata_flag_threads_into_nested_and_serialized_values(self) -> None:
        nested = {"outer": {"metadata": {"k": "v"}, "keep": "me"}}
        assert redact_sensitive_fields(nested, redact_metadata=True) == {
            "outer": {"metadata": REDACTED, "keep": "me"},
        }

        serialized = {"payload": json.dumps({"metadata": {"k": "v"}, "ok": 1})}
        result = redact_sensitive_fields(serialized, redact_metadata=True)
        assert json.loads(result["payload"]) == {"metadata": REDACTED, "ok": 1}

    def test_preserves_serialized_json_byte_for_byte_when_nothing_redacted(self) -> None:
        # A non-secret JSON payload must round-trip unchanged: re-serializing would escape non-ASCII and
        # re-space separators, corrupting downstream consumers that compare bytes.
        original = '{"note":"Grüße","items":[1,2,3]}'
        result = redact_sensitive_fields({"payload": original})
        assert result["payload"] == original

    @pytest.mark.parametrize(
        "value", ["ordinary text", "123", "true", '"json string"', pytest.param("9" * 4301, id="past-digit-limit")]
    )
    def test_preserves_non_object_strings(self, value: str) -> None:
        assert redact_sensitive_fields({"message": value, "status": "ok"}) == {
            "message": value,
            "status": "ok",
        }

    def test_handles_non_dict_non_list(self) -> None:
        assert redact_sensitive_fields("hello") == "hello"
        assert redact_sensitive_fields(42) == 42
        assert redact_sensitive_fields(None) is None

    def test_strips_signed_artifact_url_queries_only(self) -> None:
        data = {
            "artifact_url": (
                "https://api.skyvern.com/v1/artifacts/art_synthetic/content/?expiry=1800000600&kid=k1&sig=signed-secret"
            ),
            "other_url": "https://example.com/report?view=full",
        }

        assert redact_sensitive_fields(data) == {
            "artifact_url": "https://api.skyvern.com/v1/artifacts/art_synthetic/content/",
            "other_url": "https://example.com/report?view=full",
        }

    def test_strips_signed_artifact_url_embedded_mid_string(self) -> None:
        data = {
            "input": (
                "fetched https://api.skyvern.com/v1/artifacts/art_embed/content"
                "?expiry=1800000600&kid=k1&sig=embedded-secret then parsed it"
            ),
        }

        assert redact_sensitive_fields(data) == {
            "input": "fetched https://api.skyvern.com/v1/artifacts/art_embed/content then parsed it",
        }

    def test_strips_multiple_embedded_signed_urls_preserving_other_urls(self) -> None:
        data = {
            "input": (
                "a /v1/artifacts/art_a/content?sig=secret-a and "
                "https://api.skyvern.com/v1/artifacts/art_b/content?sig=secret-b but "
                "https://example.com/report?view=full stays"
            ),
        }

        result = redact_sensitive_fields(data)
        assert "secret-a" not in result["input"]
        assert "secret-b" not in result["input"]
        assert result["input"] == (
            "a /v1/artifacts/art_a/content and "
            "https://api.skyvern.com/v1/artifacts/art_b/content but "
            "https://example.com/report?view=full stays"
        )


# ---------------------------------------------------------------------------
# _is_loggable_content_type
# ---------------------------------------------------------------------------


class TestIsLoggableContentType:
    def test_json_is_loggable(self) -> None:
        assert _is_loggable_content_type("application/json") is True
        assert _is_loggable_content_type("application/json; charset=utf-8") is True

    def test_text_is_loggable(self) -> None:
        assert _is_loggable_content_type("text/plain") is True
        assert _is_loggable_content_type("text/html") is True

    def test_binary_is_not_loggable(self) -> None:
        assert _is_loggable_content_type("application/octet-stream") is False
        assert _is_loggable_content_type("image/png") is False

    def test_none_defaults_to_loggable(self) -> None:
        assert _is_loggable_content_type(None) is True


# ---------------------------------------------------------------------------
# _sanitize_response_body
# ---------------------------------------------------------------------------


def _make_request(method: str = "GET", path: str = "/api/v1/test") -> Request:
    return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})


def test_sanitize_headers_keeps_only_known_headers_and_no_query_of_a_url() -> None:
    """Catches a request log that keeps the value of a header which is not on the list."""
    assert _sanitize_headers(
        {
            "X-PostHog-Attribution": "encoded-attribution",
            "Svix-Id": "msg_fake",
            "Svix-Timestamp": "1700000000",
            "Svix-Signature": "v1,fake-signature",
            "X-Example-Signature-256": "sha256=fake",
            "X-Example-Webhook-Secret": "fake-secret",
            "X_Api_Key": "fake-key",
            "X-Skyvern": "fake-key",
            "Referer": "/callback?code=fake-code",
            "User-Agent": "probe/1.0 https://h.invalid/callback?code=fake-code",
            "X-Amzn-Trace-Id": "Root=1-67891233-abcdef012345678912345678",
            "X-Request-ID": "request-id",
        }
    ) == {
        "User-Agent": "probe/1.0 https://h.invalid/callback?[query:code]",
        "X-Amzn-Trace-Id": "Root=1-67891233-abcdef012345678912345678",
        "X-Request-ID": "request-id",
    }


class TestSanitizeResponseBody:
    @pytest.mark.parametrize("method", ["POST", "GET", "DELETE", "OPTIONS", "PATCH"])
    @pytest.mark.parametrize(
        "path",
        [
            "/mcp",
            "/mcp/",
            "/mcp/x/browser",
            "/mcp/x/browser/",
            "/mcp/.well-known/oauth-protected-resource",
            "/mcp/x/browser/.well-known/openid-configuration",
            "/mcp/unknown\npath",
        ],
    )
    def test_mcp_response_fully_redacted_before_json_parsing(
        self, method: str, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parse = MagicMock(side_effect=AssertionError("MCP bodies must stay opaque"))
        monkeypatch.setattr(request_logging.json, "loads", parse)
        request = _make_request(method, path)
        for body in ['{"result":"SYNTHETIC_SECRET"}', '[{"result":"SYNTHETIC_SECRET"}]', "{malformed"]:
            assert _sanitize_response_body(request, body, "application/json") == REDACTED
        parse.assert_not_called()

    @pytest.mark.parametrize(
        "path",
        [
            "/api/v1/credentials",
            "/v1/integrations/google/drive/picker-token",
            "/api/v1/integrations/google/drive/picker-token",
            "/api/v1/internal/gmail/native/inbox",
            "/api/v1/internal/gmail/native/organize",
            "/api/v1/internal/gmail/native/attachment",
            "/api/v1/billing/portal",
            "/api/v1/billing/trial/charge/cancel",
            "/api/v1/checkout/setup/",
            "/api/v1/desktop-machines/enrollment-codes",
        ],
    )
    def test_sensitive_endpoint_fully_redacted(self, path: str) -> None:
        request = _make_request("POST", path)
        result = _sanitize_response_body(request, '{"public_canary": "must-not-be-logged"}', "application/json")
        assert result == REDACTED

    def test_empty_body(self) -> None:
        request = _make_request()
        assert _sanitize_response_body(request, "", "application/json") == ""

    def test_none_body_returns_binary_placeholder(self) -> None:
        request = _make_request()
        assert _sanitize_response_body(request, None, "application/json") == _BINARY_PLACEHOLDER

    def test_binary_content_type_returns_placeholder(self) -> None:
        request = _make_request()
        result = _sanitize_response_body(request, "some bytes", "application/octet-stream")
        assert result == _BINARY_PLACEHOLDER

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            (
                '{"user":"alice","password":"hunter2","api_key":"sk-123","credential_id":"cred_123","page_token":"abc"}',
                {
                    "user": REDACTED,
                    "password": REDACTED,
                    "api_key": REDACTED,
                    "credential_id": "cred_123",
                    "page_token": REDACTED,
                },
            ),
            (
                '{"detail":{"code":"run_limit","message":"Too many runs","request":"sk-123"}}',
                {"detail": {"code": "run_limit", "message": "Too many runs", "request": REDACTED}},
            ),
            (
                '{"detail":"download failed for https://api.skyvern.com/v1/artifacts/art_err/content'
                "?expiry=1800000600&kid=k1&sig=sk-123 after 3 retries; https://storage.invalid/c.pdf?sig=sk-123"
                '"}',
                {
                    "detail": "download failed for https://api.skyvern.com/v1/artifacts/art_err/content after 3 retries; "
                    "https://storage.invalid/c.pdf?[query:sig]"
                },
            ),
            (
                json.dumps(
                    {
                        "detail": json.dumps(
                            {"n": '{"u": "/v1/artifacts/art_err/content?kid=k1&sig=sk-123", "password": "sk-123"}'}
                        )
                    }
                ),
                {"detail": json.dumps({"n": '{"u": "/v1/artifacts/art_err/content", "password": "****"}'})},
            ),
            (
                json.dumps({"detail": r"no file at https:\/\/user:sk-123@storage.invalid\/c.pdf#sk-123"}),
                {"detail": "no file at https://storage.invalid/c.pdf"},
            ),
            (json.dumps({"detail": '{"n": {"password": "sk-123"}, "n": 1}'}), {"detail": '{"n": 1}'}),
            (json.dumps({"detail": '{"password": "sk-123", "n": ' + "9" * 4301 + "}"}), {"detail": REDACTED}),
            (
                '{"detail":[{"loc":"sk-123","msg":"Field required"}],"other_fields":"sk-123"}',
                {"detail": [{"loc": REDACTED, "msg": "Field required"}], "other_fields": REDACTED},
            ),
            ("plain text with sk-123", REDACTED),
        ],
    )
    def test_an_answer_keeps_ids_and_its_error_and_blanks_every_other_value(self, body: str, expected: object) -> None:
        """Catches a request log that keeps a value which an answer repeats from its request."""
        result = _sanitize_response_body(_make_request(), body, "application/json")
        assert (result if expected == REDACTED else json.loads(result)) == expected

    def test_truncates_long_body(self) -> None:
        request = _make_request()
        long_body = json.dumps({"detail": "x" * (_MAX_BODY_LENGTH + 500)})
        result = _sanitize_response_body(request, long_body, "application/json")
        assert result.endswith("...[truncated]")
        assert len(result) == _MAX_BODY_LENGTH + len("...[truncated]")

    def test_sensitive_endpoint_trailing_slash(self) -> None:
        request = _make_request("POST", "/api/v1/credentials/")
        result = _sanitize_response_body(request, '{"data": "value"}', "application/json")
        assert result == REDACTED

    def test_malformed_json_credential_mutation_response_is_redacted(self) -> None:
        request = _make_request("PUT", "/api/v1/credentials/cred_123/rotate")
        result = _sanitize_response_body(request, '{"private_key":"secret"', "application/json")
        assert result == REDACTED

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/credentials/totp"),
            ("POST", "/v1/credentials/totp/"),
            ("POST", "/v1/otp-bound/credentials/totp"),
            ("POST", "/v1/otp-bound/credentials/totp/"),
            ("POST", "/api/v1/totp"),
            ("POST", "/api/v1/totp/"),
            ("GET", "/v1/credentials/totp"),
            ("GET", "/v1/credentials/totp/"),
        ],
    )
    def test_totp_endpoints_response_redacted(self, method: str, path: str) -> None:
        request = _make_request(method, path)
        body = json.dumps({"code": "123456", "content": "Your code is 123456"})
        result = _sanitize_response_body(request, body, "application/json")
        assert result == REDACTED


class TestSanitizeBody:
    @pytest.mark.parametrize("method", ["POST", "GET", "DELETE", "OPTIONS", "PATCH"])
    @pytest.mark.parametrize(
        "path",
        [
            "/mcp",
            "/mcp/",
            "/mcp/x/browser",
            "/mcp/x/browser/",
            "/mcp/.well-known/oauth-authorization-server",
            "/mcp/x/browser/.well-known/oauth-protected-resource",
            "/mcp/unknown\npath",
        ],
    )
    def test_mcp_request_fully_redacted_before_json_parsing(
        self, method: str, path: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parse = MagicMock(side_effect=AssertionError("MCP bodies must stay opaque"))
        monkeypatch.setattr(request_logging.json, "loads", parse)
        request = _make_request(method, path)
        for body in [b'{"params":"SYNTHETIC_SECRET"}', b'[{"params":"SYNTHETIC_SECRET"}]', b"{malformed"]:
            assert _sanitize_body(request, body, "application/json") == REDACTED
        parse.assert_not_called()

    @pytest.mark.parametrize(
        ("method", "path", "body", "names"),
        [
            *(
                ("POST", path, '{"message":"sk-123"}', {"fields": ["message"], "other_fields": 0})
                for path in ("/mcpx", "/mcpserver", "/api/v1/mcp-something", "/v1/mcp", "/v1/custom-llms")
            ),
            ("GET", "/v1/tasks", '{"user": "alice"}', {"fields": [], "other_fields": 1}),
            ("GET", "/api/v1/credentials/cred_123", '{"status":"ok"}', {"fields": [], "other_fields": 1}),
            (
                "POST",
                "/v1/webhook/trigger/wpid_1",
                '{"message":{"sk-123":"a"},"status":"sk-123","sk-123":null}',
                {"fields": ["message"], "other_fields": 2},
            ),
            ("POST", "/v1/tasks", '{"private_key":"secret"', {}),
            ("POST", "/v1/tasks", '["sk-123"]', {}),
            ("POST", "/v1/tasks", '{"n":' + "1" * 5000 + "}", {}),
            ("POST", "/v1/tasks", "[" * 100_000, {}),
        ],
    )
    def test_any_other_request_logs_its_size_and_the_names_that_our_routes_declare(
        self, method: str, path: str, body: str, names: dict[str, typing.Any]
    ) -> None:
        """Catches a request log that keeps the text of a request to an address without a route."""
        app = FastAPI()

        @app.post("/messages")
        async def post_message(message: str = Body(embed=True)) -> None: ...

        request = _make_request(method, path)
        request.scope["app"] = app
        assert json.loads(_sanitize_body(request, body.encode(), "application/json")) == {"size": len(body), **names}

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/credentials",
            "/api/v1/internal/gmail/organize",
            "/api/v1/internal/gmail/native/organize",
            "/api/v1/organizations/o_1/account-deletion/adr_1/confirm",
            "/api/v1/internal/account-deletion/o_1/adr_1/confirm",
            "/api/v1/app-events/example_app",
        ],
    )
    def test_sensitive_endpoint_request_fully_redacted(self, path: str) -> None:
        request = _make_request("POST", path)
        body = (
            b'{"password": "synthetic", "folder": "synthetic", "message_ids": ["synthetic"], "grants": ["synthetic"]}'
        )
        result = _sanitize_body(request, body, "application/json")
        assert result == REDACTED

    @pytest.mark.parametrize(
        "content_type",
        ["application/json", "multipart/form-data; boundary=recipe-boundary"],
    )
    def test_recipe_apply_request_body_fully_redacted(self, content_type: str) -> None:
        request = _make_request("POST", "/v1/recipes/jobs/apply")
        body = b'{"username":"customer-login","2fa_identifier":"otp@example.com","password":"secret"}'

        result = _sanitize_body(request, body, content_type)

        assert result == REDACTED
        assert "customer-login" not in result
        assert "otp@example.com" not in result

    def test_every_ember_post_body_is_opaque_and_each_old_route_has_a_twin(self) -> None:
        routes = [
            route
            for route in ember_routes.base_router.routes
            if isinstance(route, APIRoute) and route.endpoint.__module__ == ember_routes.__name__
        ]
        neutral = {"/workflow/suggest-goal", "/workflow/convert-yaml-to-blocks"}
        old = {
            (route.path.removeprefix("/workflow/copilot/"), frozenset(route.methods), route.endpoint)
            for route in routes
            if route.path.startswith("/workflow/copilot/")
        }
        new = {
            (route.path.removeprefix("/ember/").removeprefix("/workflow/"), frozenset(route.methods), route.endpoint)
            for route in routes
            if route.path.startswith("/ember/") or route.path in neutral
        }
        assert len(old) == 20
        assert old <= new

        literal = b'{"mode":"ask","message":"password InlineSecret123!"}'
        for route in routes:
            if "POST" in route.methods and (
                route.path.startswith(("/workflow/copilot/", "/ember/")) or route.path in neutral
            ):
                result = _sanitize_body(_make_request("POST", "/v1" + route.path), literal, "application/json")
                assert result == REDACTED, route.path

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("PUT", "/api/v1/google/oauth/config", b'{"client_id": "cid", "client_secret": "secret"}'),
            ("PUT", "/v1/google/oauth/config", b'{"client_id": "cid", "client_secret": "secret"}'),
            ("POST", "/api/v1/google/oauth/callback", b'{"code": "4/0Adeu...", "state": "nonce"}'),
            ("POST", "/v1/google/oauth/callback", b'{"code": "4/0Adeu...", "state": "nonce"}'),
        ],
    )
    def test_google_oauth_request_redacted(self, method: str, path: str, body: bytes) -> None:
        assert _sanitize_body(_make_request(method, path), body, "application/json") == REDACTED

    @pytest.mark.parametrize("path", ["/api/v1/skyplane/authority/session", "/api/v1/skyplane/authority/feedback"])
    def test_skyplane_authority_request_and_response_are_fully_redacted(self, path: str) -> None:
        request = _make_request("POST", path)
        body = '{"job_capability":"cap-secret","summary":"customer text","details":"more customer text"}'

        assert _sanitize_body(request, body.encode(), "application/json") == REDACTED
        assert _sanitize_response_body(request, body, "application/json") == REDACTED

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/credentials/cred_123/rotate"),
            ("PUT", "/api/v1/credentials/cred_123"),
        ],
    )
    def test_malformed_json_credential_mutation_request_is_redacted(self, method: str, path: str) -> None:
        request = _make_request(method, path)
        result = _sanitize_body(request, b'{"private_key":"secret"', "application/json")
        assert result == REDACTED

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/credentials/totp"),
            ("POST", "/v1/credentials/totp/"),
            ("POST", "/v1/otp-bound/credentials/totp"),
            ("POST", "/v1/otp-bound/credentials/totp/"),
            ("POST", "/api/v1/totp"),
            ("POST", "/api/v1/totp/"),
            ("GET", "/v1/credentials/totp"),
            ("GET", "/v1/credentials/totp/"),
        ],
    )
    def test_totp_endpoints_request_redacted(self, method: str, path: str) -> None:
        request = _make_request(method, path)
        body = b'{"totp_identifier": "x@y.com", "content": "Your code is 123456"}'
        result = _sanitize_body(request, body, "application/json")
        assert result == REDACTED


# ---------------------------------------------------------------------------
# log_raw_request_middleware — which requests produce an api.raw_request log
# ---------------------------------------------------------------------------


class _ScopeCopyingMiddleware:
    """Models the ASGI scope rewrites used by the cloud MCP routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["path"].startswith("/mcp"):
            scope = dict(scope)
        await self.app(scope, receive, send)


def _make_app(unhandled_exception_status: int = 500) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.exception_handler(Exception)
    async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        response = JSONResponse(status_code=unhandled_exception_status, content={"detail": type(exc).__name__})
        log_raw_request_exception(response.status_code)
        return response

    @app.get("/ndjson-stream")
    async def ndjson_stream() -> StreamingResponse:
        async def lines() -> typing.AsyncIterator[bytes]:
            yield b'{"task_id":"tsk_1"}\n'

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    @app.get("/heartbeat")
    async def heartbeat() -> dict:
        return {"ok": True}

    @app.post("/tasks")
    async def create_task() -> dict:
        return {
            "created": True,
            "artifact_url": (
                "https://api.skyvern.com/v1/artifacts/art_response/content?expiry=1800000300&kid=k1&sig=response-secret"
            ),
        }

    @app.post("/_test_request_logging_org")
    async def create_org_task(error: bool = False) -> dict:
        set_request_organization("o_request_log")
        if error:
            raise HTTPException(status_code=403, detail="response value")
        return {"accepted": True}

    @app.post("/api/v1/workflows/{workflow_id}/schedules")
    async def create_invalid_schedule(workflow_id: str) -> JSONResponse:
        set_request_organization("o_request_log")
        return JSONResponse(
            status_code=400,
            content={"detail": f"Missing schedule parameters for workflow {workflow_id}: SYNTHETIC_MISSING_PARAMETER"},
        )

    @app.post("/_test_request_logging_org_boom")
    async def create_org_task_boom() -> dict:
        set_request_organization("o_request_log")
        raise ValueError("request failed")

    @app.post("/integration-platform")
    async def integration_platform() -> dict:
        identity = get_request_principal_state()
        return {"integration_platform": identity.integration_platform if identity else None}

    @app.post("/v1/browser_sessions/{browser_session_id}/action_logs")
    async def create_action_logs(browser_session_id: str) -> dict:
        return {"accepted": 1, "browser_session_id": browser_session_id}

    @app.get("/missing")
    async def missing() -> dict:
        raise HTTPException(status_code=404, detail="not found")

    @app.get("/protected")
    async def protected() -> dict:
        raise HTTPException(status_code=403, detail="Invalid credentials")

    @app.get("/payment-required")
    async def payment_required() -> dict:
        raise HTTPException(status_code=402, detail="Payment Required")

    @app.post("/runs/shed")
    async def shed_run_submission() -> dict:
        gate = RunSubmissionGate(limit=1, wait_seconds=0.01)
        async with gate.slot(), gate.slot():
            return {"dispatched": True}

    @app.post("/runs/unavailable")
    async def unavailable() -> dict:
        raise HTTPException(status_code=503, detail="Service unavailable")

    @app.post("/post-only")
    async def post_only() -> dict:
        return {"ok": True}

    @app.get("/v1/credentials/totp")
    async def get_totp() -> dict:
        return {"code": "123456", "content": "Your code is 123456"}

    app.state.boom_error = ValueError("kaboom")

    @app.get("/boom")
    async def boom() -> dict:
        raise app.state.boom_error

    @app.get("/mcp/boom")
    async def mcp_boom() -> dict:
        raise app.state.boom_error

    app.state.stream_error = ValueError("stream failed")

    @app.post("/stream-error")
    async def stream_error() -> StreamingResponse:
        async def body() -> typing.AsyncGenerator[bytes]:
            yield b"first event\\n\\n"
            raise app.state.stream_error

        return StreamingResponse(body(), media_type="text/event-stream")

    @app.api_route("/mcp", methods=["POST", "GET", "DELETE", "OPTIONS"])
    @app.api_route("/mcp/{path:path}", methods=["POST", "GET", "DELETE", "OPTIONS"])
    async def mcp_response(request: Request) -> Response:
        app.state.mcp_request_body = await request.body()
        if request.query_params.get("stream"):

            async def events() -> typing.AsyncIterator[bytes]:
                yield b"data: SYNTHETIC_SECRET_RESULT\n\n"

            return StreamingResponse(events(), media_type="text/event-stream", status_code=202)
        return JSONResponse(
            {"jsonrpc": "2.0", "result": {"content": "SYNTHETIC_SECRET_RESULT"}},
            status_code=int(request.query_params.get("status", "200")),
        )

    return app


@pytest.fixture(scope="module")
def real_api_app() -> FastAPI:
    # Tests register routes on this one app, so each route path must be unique within the module.
    # The first create_api_app() in a process runs setup_logger(), which replaces the interpreter hooks.
    hooks = (sys.excepthook, threading.excepthook, sys.unraisablehook)
    app = api_app.create_api_app()
    sys.excepthook, threading.excepthook, sys.unraisablehook = hooks
    return app


def test_every_route_serving_a_run_handler_is_a_run_route(real_api_app: FastAPI) -> None:
    def concrete(route: APIRoute, method: str) -> Request:
        return _make_request(method, re.sub(r"\{[^}]+\}", "x_1", route.path))

    routes = [
        (route, method)
        for route in real_api_app.routes
        if isinstance(route, APIRoute)
        for method in route.methods & {"POST", "PUT"}
    ]
    run_handlers = {route.endpoint for route, method in routes if _is_run_payload_endpoint(concrete(route, method))}
    uncovered = sorted(
        f"{method} {route.path}"
        for route, method in routes
        if route.endpoint in run_handlers and not _is_run_payload_endpoint(concrete(route, method))
    )
    assert uncovered == []
    assert {"POST /v1/agents/runs/{workflow_run_id}/retry", "POST /v1/agents/{workflow_permanent_id}/schedules"} <= {
        f"{method} {route.path}" for route, method in routes if route.endpoint in run_handlers
    }


@pytest.fixture
def log_mock(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr(request_logging, "LOG", mock)
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", True)
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS_SUCCESSFUL_READS", False)
    return mock


class TestMiddlewareLogVolume:
    @pytest.mark.parametrize("status_code", [200, 403, 500])
    @pytest.mark.parametrize(
        "body",
        [
            (
                '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"skyvern_evaluate",'
                '"arguments":{"expression":"() => fetch(\\"sk-test-evaluate\\")"}}}'
            ),
            '{"params":{"prompt":"Use SYNTHETIC_SECRET_PROMPT to continue"}}',
            '{"params":{"arguments":{"nested":[{"value":"SYNTHETIC_SECRET_NESTED"}]}}}',
            "{malformed SYNTHETIC_SECRET_MALFORMED",
            '[{"params":{"prompt":"SYNTHETIC_SECRET_BATCH"}}]',
        ],
        ids=["evaluate", "prompt", "nested", "malformed", "batch"],
    )
    def test_mcp_log_payload_excludes_request_and_result_secrets(
        self, log_mock: MagicMock, body: str, status_code: int
    ) -> None:
        app = _make_app()
        response = TestClient(app).post(
            f"/mcp/x/browser/?status={status_code}",
            content=body,
            headers={
                "content-type": "application/json",
                "authorization": "Bearer sk-test-auth",
                "x-api-key": "sk-test-api-key",
            },
        )
        assert response.status_code == status_code
        assert response.json()["result"]["content"] == "SYNTHETIC_SECRET_RESULT"
        assert app.state.mcp_request_body == body.encode()
        assert len(log_mock.mock_calls) == 1
        call = log_mock.mock_calls[0]
        assert call[0] == ("error" if status_code >= 500 else "warning" if status_code >= 400 else "info")
        assert call.args == ("api.raw_request",)
        fields = call.kwargs
        assert fields["body"] == fields["response_body"] == REDACTED
        assert fields["error_body"] == (REDACTED if status_code >= 400 else None)
        assert fields["method"] == "POST"
        assert fields["path"] == "/mcp/x/browser/"
        assert fields["status_code"] == status_code
        assert fields["duration_seconds"] >= 0
        assert "authorization" not in fields["headers"]
        assert "x-api-key" not in fields["headers"]
        assert "SYNTHETIC_SECRET" not in repr(call)
        assert "sk-test-" not in repr(call)

    def test_ndjson_stream_logs_once_without_reading_body(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS_SUCCESSFUL_READS", True)
        read_body = AsyncMock(side_effect=AssertionError("NDJSON must not be buffered for logging"))
        monkeypatch.setattr(request_logging, "_get_response_body_str", read_body)

        response = TestClient(_make_app()).get("/ndjson-stream")

        assert response.status_code == 200
        assert response.content == b'{"task_id":"tsk_1"}\n'
        read_body.assert_not_awaited()
        assert log_mock.info.call_args.kwargs["response_body"] == "<streaming>"

    @pytest.mark.parametrize("method", ["POST", "GET"])
    def test_mcp_stream_logs_once_without_reading_body(
        self, log_mock: MagicMock, method: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_body = AsyncMock(side_effect=AssertionError("SSE must not be buffered for logging"))
        monkeypatch.setattr(request_logging, "_get_response_body_str", read_body)
        response = TestClient(_make_app()).request(
            method,
            "/mcp/?stream=1",
            content="SYNTHETIC_SECRET_REQUEST",
        )
        assert response.status_code == 202
        assert response.content == b"data: SYNTHETIC_SECRET_RESULT\n\n"
        read_body.assert_not_awaited()
        assert len(log_mock.mock_calls) == 1
        call = log_mock.info.call_args
        assert call.args == ("api.raw_request",)
        assert call.kwargs["body"] == REDACTED
        assert call.kwargs["response_body"] == "<streaming>"
        assert call.kwargs["status_code"] == 202
        assert call.kwargs["duration_seconds"] >= 0
        assert "SYNTHETIC_SECRET" not in repr(call)

    def test_mcp_exception_logs_once_with_redacted_request(self, log_mock: MagicMock) -> None:
        response = TestClient(_make_app(), raise_server_exceptions=False).request(
            "GET",
            "/mcp/boom",
            content="SYNTHETIC_SECRET_REQUEST",
            headers={"authorization": "Bearer sk-test-auth"},
        )
        assert response.status_code == 500
        assert len(log_mock.mock_calls) == 1
        call = log_mock.error.call_args
        assert call.args == ("api.raw_request",)
        assert call.kwargs["body"] == REDACTED
        assert call.kwargs["error_type"] == "builtins.ValueError"
        assert call.kwargs["status_code"] == 500
        assert call.kwargs["duration_seconds"] >= 0
        assert "SYNTHETIC_SECRET" not in repr(call)
        assert "sk-test-auth" not in repr(call)

    def test_scope_rewrite_keeps_unhandled_exception_logging(self, log_mock: MagicMock) -> None:
        app = _make_app()
        app.add_middleware(_ScopeCopyingMiddleware)

        response = TestClient(app, raise_server_exceptions=False).get("/mcp/boom")

        assert response.status_code == 500
        log_mock.error.assert_called_once()
        assert log_mock.error.call_args.args[0] == "api.raw_request"
        assert log_mock.error.call_args.kwargs["status_code"] == response.status_code

    def test_api_app_logs_unhandled_exception_with_its_500_response(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, real_api_app: FastAPI
    ) -> None:
        monkeypatch.setattr(api_app, "LOG", MagicMock())
        app = real_api_app

        @app.get("/_test_request_logging_boom")
        async def boom() -> None:
            raise ValueError("kaboom")

        response = TestClient(app, raise_server_exceptions=False).get("/_test_request_logging_boom")

        assert response.status_code == 500
        log_mock.error.assert_called_once()
        assert log_mock.error.call_args.args[0] == "api.raw_request"
        assert log_mock.error.call_args.kwargs["status_code"] == response.status_code

    def test_api_app_logs_exception_across_outer_base_http_task_boundary(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def outer_base_http_middleware(
            request: Request, call_next: typing.Callable[[Request], typing.Awaitable[Response]]
        ) -> Response:
            return await call_next(request)

        def configure_api_app(app: FastAPI) -> None:
            app.middleware("http")(outer_base_http_middleware)

        monkeypatch.setattr(api_app, "LOG", MagicMock())
        monkeypatch.setattr(
            api_app,
            "start_forge_app",
            lambda **_kwargs: SimpleNamespace(setup_api_app=configure_api_app),
        )
        app = api_app.create_api_app()

        @app.get("/_test_request_logging_outer_base_http_boom")
        async def boom() -> None:
            raise ValueError("kaboom")

        response = TestClient(app, raise_server_exceptions=False).get("/_test_request_logging_outer_base_http_boom")

        assert response.status_code == 500
        log_mock.error.assert_called_once()
        assert log_mock.error.call_args.args[0] == "api.raw_request"
        assert log_mock.error.call_args.kwargs["status_code"] == response.status_code

    def test_authenticated_request_is_attributed_to_its_organization(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, real_api_app: FastAPI
    ) -> None:
        """Per-org error-rate monitors need customer identity on every api.raw_request row.

        Auth resolves inside api_app's own BaseHTTPMiddleware layers, whose child tasks do not
        propagate rebound ContextVars back up to the logging middleware that emits the row.
        """
        monkeypatch.setattr(api_app, "LOG", MagicMock())
        app = real_api_app

        @app.post("/_test_request_logging_authed")
        async def authed() -> dict:
            # A same-day org is 0 days old; the record must still carry the age as a number.
            now = datetime.now(UTC)
            apply_request_org_context(
                Organization(
                    organization_id="o_000000000000000000",
                    organization_name="Acme Corp",
                    created_at=now,
                    modified_at=now,
                )
            )
            return {"ok": True}

        response = TestClient(app).post("/_test_request_logging_authed")

        assert response.status_code == 200
        logged = log_mock.info.call_args.kwargs
        assert logged["organization_id"] == "o_000000000000000000"
        assert logged["organization_name"] == "Acme Corp"
        assert type(logged["org_age"]) is int and logged["org_age"] == 0

    def test_unhandled_exception_is_attributed_to_its_organization(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, real_api_app: FastAPI
    ) -> None:
        monkeypatch.setattr(api_app, "LOG", MagicMock())
        app = real_api_app

        @app.post("/_test_request_logging_authed_boom")
        async def boom() -> None:
            set_request_organization("o_000000000000000000", "Acme Corp")
            raise ValueError("kaboom")

        response = TestClient(app, raise_server_exceptions=False).post("/_test_request_logging_authed_boom")

        assert response.status_code == 500
        assert log_mock.error.call_args.kwargs["organization_id"] == "o_000000000000000000"

    @pytest.mark.parametrize("allow_bodies", [False, True])
    @pytest.mark.parametrize("error", [False, True])
    def test_authenticated_request_bodies_follow_agent_function_policy(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, allow_bodies: bool, error: bool
    ) -> None:
        agent_function = AgentFunction() if allow_bodies else _NoRequestBodiesAgentFunction()
        monkeypatch.setattr(forge_app, "AGENT_FUNCTION", agent_function)

        response = TestClient(_make_app()).post(
            "/_test_request_logging_org", params={"error": error}, json={"input": "request value"}
        )

        expected_status = 403 if error else 200
        assert response.status_code == expected_status
        logged = (log_mock.warning if error else log_mock.info).call_args.kwargs
        assert logged["organization_id"] == "o_request_log"
        assert {"method", "path", "status_code", "duration_seconds"} <= logged.keys()
        assert ({"body", "response_body", "error_body"} <= logged.keys()) is allow_bodies
        if allow_bodies:
            assert agent_function.should_log_request_bodies("o_request_log") is True
            assert json.loads(logged["body"])["other_fields"] == 1
            if error:
                assert logged["error_body"] == logged["response_body"]
            else:
                assert "accepted" in logged["response_body"]

    @pytest.mark.parametrize("allow_bodies", [False, True])
    def test_schedule_validation_error_has_safe_classification(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, allow_bodies: bool
    ) -> None:
        events: list[dict[str, typing.Any]] = []
        client = SimpleNamespace(capture=lambda **event: events.append(event))
        monkeypatch.setattr(analytics, "_resolve_posthog_client", lambda **_: client)
        monkeypatch.setattr(request_logging.settings, "SKYVERN_TELEMETRY", False)
        monkeypatch.setattr(request_logging.settings, "SKYVERN_DEVELOPER_TELEMETRY", True)
        monkeypatch.setattr(
            forge_app,
            "AGENT_FUNCTION",
            AgentFunction() if allow_bodies else _NoRequestBodiesAgentFunction(),
        )

        response = TestClient(_make_app()).post(
            "/api/v1/workflows/wpid_test/schedules?param=SYNTHETIC_QUERY",
            headers={
                "X-Fern-SDK-Name": "@skyvern/client",
                "X-Fern-Language": "JavaScript",
                "X-Fern-SDK-Version": "v1.2.3.4-rc.1",
                "X-Fern-Runtime-Version": "3.13.5-SYNTHETIC_RUNTIME",
            },
            json={"SYNTHETIC_REQUEST_SECRET": "SYNTHETIC_REQUEST_VALUE"},
        )

        assert response.status_code == 400
        (event,) = events
        assert event["event"] == "sdk_api_call" and event["distinct_id"] == "org:o_request_log"
        properties = event["properties"]
        assert properties["organization_id"] == "o_request_log"
        assert properties["client_kind"] == "node-sdk" and properties["ok"] is False
        assert properties["sdk_version"] == "v1.2.3.4-rc.1"
        assert properties["sdk_runtime_version"] is None
        assert properties["route"] == "/api/v1/workflows/{workflow_id}/schedules"
        assert properties["error_code"] == "missing_schedule_parameters"
        assert "wpid_test" not in repr(event) and "SYNTHETIC_" not in repr(event)
        logged = log_mock.warning.call_args.kwargs
        assert logged["error_code"] == "missing_schedule_parameters"
        assert ({"body", "response_body", "error_body"} <= logged.keys()) is allow_bodies
        if allow_bodies:
            assert "SYNTHETIC_MISSING_PARAMETER" in logged["error_body"]
        else:
            assert "SYNTHETIC_MISSING_PARAMETER" not in repr(log_mock.warning.call_args)
            assert "SYNTHETIC_REQUEST_SECRET" not in repr(log_mock.warning.call_args)
            assert "SYNTHETIC_REQUEST_VALUE" not in repr(log_mock.warning.call_args)

    @pytest.mark.parametrize(
        ("status_code", "response_body"),
        [
            (400, '{"detail":"Unknown schedule parameters for workflow wpid_test: name"}'),
            (403, '{"detail":"Missing schedule parameters for workflow wpid_test: name"}'),
            (400, "not json"),
            (400, "[]"),
        ],
    )
    def test_schedule_validation_error_code_ignores_other_responses(self, status_code: int, response_body: str) -> None:
        assert request_logging._schedule_validation_error_code(status_code, response_body) is None

    def test_unhandled_request_body_is_omitted_when_agent_function_disallows_it(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(forge_app, "AGENT_FUNCTION", _NoRequestBodiesAgentFunction())

        response = TestClient(_make_app(), raise_server_exceptions=False).post(
            "/_test_request_logging_org_boom", json={"input": "request value"}
        )

        assert response.status_code == 500
        logged = log_mock.error.call_args.kwargs
        assert logged["organization_id"] == "o_request_log"
        assert "body" not in logged
        assert {"method", "path", "status_code", "duration_seconds"} <= logged.keys()

    def test_request_without_resolved_organization_keeps_body_logging(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(forge_app, "AGENT_FUNCTION", _NoRequestBodiesAgentFunction())

        response = TestClient(_make_app()).post("/tasks", json={"input": "request value"})

        assert response.status_code == 200
        logged = log_mock.info.call_args.kwargs
        assert "organization_id" not in logged
        assert {"body", "response_body", "error_body"} <= logged.keys()

    def test_organization_does_not_leak_into_a_later_unauthenticated_request(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, real_api_app: FastAPI
    ) -> None:
        monkeypatch.setattr(api_app, "LOG", MagicMock())
        app = real_api_app

        @app.post("/_test_request_logging_authed_then_anonymous")
        async def authed() -> dict:
            set_request_organization("o_000000000000000000", "Acme Corp")
            return {"ok": True}

        @app.post("/_test_request_logging_anonymous")
        async def anonymous() -> dict:
            return {"ok": True}

        client = TestClient(app)
        client.post("/_test_request_logging_authed_then_anonymous")
        response = client.post("/_test_request_logging_anonymous")

        assert response.status_code == 200
        logged = log_mock.info.call_args.kwargs
        assert "organization_id" not in logged
        assert "organization_name" not in logged

    def test_action_log_request_and_response_bodies_are_fully_redacted(self, log_mock: MagicMock) -> None:
        client = TestClient(_make_app())
        secret = "sk-test-action-log-secret"

        response = client.post(
            "/v1/browser_sessions/pbs_test/action_logs",
            json={"events": [{"selector": f'input[value="{secret}"]'}]},
        )

        assert response.status_code == 200
        log_mock.info.assert_called_once()
        assert log_mock.info.call_args.kwargs["body"] == REDACTED
        assert log_mock.info.call_args.kwargs["response_body"] == REDACTED
        assert secret not in str(log_mock.info.call_args)

    def test_successful_sensitive_get_keeps_redacted_audit_line(self, log_mock: MagicMock) -> None:
        """OTP/credential reads must leave an audit trail even though they are successful reads."""
        client = TestClient(_make_app())
        response = client.get("/v1/credentials/totp")
        assert response.status_code == 200
        log_mock.info.assert_called_once()
        assert log_mock.info.call_args.args[0] == "api.raw_request"
        assert log_mock.info.call_args.kwargs["response_body"] == REDACTED

    def test_successful_get_is_not_logged(self, log_mock: MagicMock) -> None:
        client = TestClient(_make_app())
        response = client.get("/heartbeat")
        assert response.status_code == 200
        log_mock.info.assert_not_called()
        log_mock.warning.assert_not_called()
        log_mock.error.assert_not_called()

    def test_successful_get_logged_when_reads_enabled(
        self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS_SUCCESSFUL_READS", True)
        client = TestClient(_make_app())
        response = client.get("/heartbeat")
        assert response.status_code == 200
        log_mock.info.assert_called_once()
        assert log_mock.info.call_args.args[0] == "api.raw_request"

    def test_successful_post_is_logged(self, log_mock: MagicMock) -> None:
        client = TestClient(_make_app())
        response = client.post("/tasks", headers={"user-agent": "Zapier"})
        assert response.status_code == 200
        log_mock.info.assert_called_once()
        assert log_mock.info.call_args.args[0] == "api.raw_request"
        assert log_mock.info.call_args.kwargs["integration_platform"] == "zapier"
        assert log_mock.info.call_count + log_mock.warning.call_count + log_mock.error.call_count == 1

    def test_normalized_platform_is_available_to_run_routes(self, log_mock: MagicMock) -> None:
        client = TestClient(_make_app())
        response = client.post("/integration-platform", headers={"user-agent": "n8n"})

        assert response.status_code == 200
        assert response.json() == {"integration_platform": "n8n"}
        assert log_mock.info.call_args_list[0].kwargs["integration_platform"] == "n8n"

        missing_user_agent = client.post("/integration-platform", headers={"user-agent": ""})

        assert missing_user_agent.status_code == 200
        assert missing_user_agent.json() == {"integration_platform": None}
        assert "integration_platform" not in log_mock.info.call_args.kwargs

    def test_successful_post_survives_log_failure(self, log_mock: MagicMock) -> None:
        log_mock.info.side_effect = RuntimeError("log sink unavailable")

        response = TestClient(_make_app()).post("/tasks")

        assert response.status_code == 200
        log_mock.info.assert_called_once()

    def test_403_get_keeps_datadog_monitor_contract(self, log_mock: MagicMock) -> None:
        """The 403-spike monitors query api.raw_request status:warn @status_code:403."""
        client = TestClient(_make_app())
        response = client.get("/protected")
        assert response.status_code == 403
        log_mock.warning.assert_called_once()
        assert log_mock.warning.call_args.args[0] == "api.raw_request"
        assert log_mock.warning.call_args.kwargs["status_code"] == 403

    @pytest.mark.parametrize(("path", "level"), [("/runs/shed", "warning"), ("/runs/unavailable", "error")])
    def test_shed_run_submission_logs_at_warning_while_other_503s_stay_errors(
        self, log_mock: MagicMock, path: str, level: str
    ) -> None:
        response = TestClient(_make_app()).post(path)

        assert response.status_code == 503
        assert [(call[0], call.kwargs["status_code"]) for call in log_mock.mock_calls] == [(level, 503)]

    def test_artifact_url_queries_are_redacted_from_logged_bodies(self, log_mock: MagicMock) -> None:
        client = TestClient(_make_app())
        response = client.post(
            "/tasks",
            json={
                "file_url": (
                    "https://api.skyvern.com/v1/artifacts/art_request/content/"
                    "?expiry=1800000300&kid=k1&sig=request-secret"
                ),
                "source": "https://storage.invalid/a.pdf?X-Amz-Security-Token=1|request-secret&X-Amz-Signature=request-secret",
                "search_url": "https://storage.invalid/find?name=Blue request-secret&sig=request-secret",
                "note": '{"links": ["https://storage.invalid/b.pdf?se=2030&sig=request-secret"], "password": "request-secret"}',
            },
        )

        assert response.status_code == 200
        logged = log_mock.info.call_args.kwargs
        assert json.loads(logged["body"])["other_fields"] == 4
        assert json.loads(logged["response_body"])["artifact_url"] == (
            "https://api.skyvern.com/v1/artifacts/art_response/content"
        )
        assert "request-secret" not in repr(logged)
        assert "response-secret" not in repr(logged)

    @pytest.mark.parametrize("unhandled_exception_status", [500, 503])
    def test_exception_path_logs_the_status_received_by_the_client(
        self, log_mock: MagicMock, unhandled_exception_status: int
    ) -> None:
        client = TestClient(_make_app(unhandled_exception_status), raise_server_exceptions=False)
        response = client.get("/boom", headers={"user-agent": "Workato"})
        assert response.status_code == unhandled_exception_status
        log_mock.error.assert_called_once()
        assert log_mock.error.call_args.args[0] == "api.raw_request"
        assert log_mock.error.call_args.kwargs["status_code"] == response.status_code
        assert log_mock.error.call_args.kwargs["integration_platform"] == "workato"

    def test_exception_path_reraises_the_original_error_if_logging_fails(self, log_mock: MagicMock) -> None:
        log_mock.error.side_effect = RuntimeError("log sink unavailable")
        app = _make_app()
        client = TestClient(app)

        with pytest.raises(ValueError, match="kaboom") as raised:
            client.get("/boom")

        assert raised.value is app.state.boom_error
        log_mock.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_partially_started_mutating_stream_logs_once_with_client_status(self, log_mock: MagicMock) -> None:
        app = _make_app()
        messages: list[dict[str, typing.Any]] = []
        request_sent = False

        async def receive() -> dict[str, typing.Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, typing.Any]) -> None:
            messages.append(message)

        with pytest.raises(ValueError) as raised:
            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/stream-error",
                    "raw_path": b"/stream-error",
                    "query_string": b"",
                    "root_path": "",
                    "headers": [],
                    "client": ("testclient", 50000),
                    "server": ("testserver", 80),
                    "extensions": {},
                },
                receive,
                send,
            )

        assert raised.value is app.state.stream_error
        assert messages[0]["status"] == 200
        log_mock.error.assert_called_once()
        assert log_mock.error.call_args.args[0] == "api.raw_request"
        assert log_mock.error.call_args.kwargs["status_code"] == messages[0]["status"]
        assert log_mock.info.call_count + log_mock.warning.call_count + log_mock.error.call_count == 1

    def test_disabled_middleware_logs_nothing(self, log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", False)
        client = TestClient(_make_app())
        client.post("/tasks")
        log_mock.info.assert_not_called()


# The API's container log driver splits a longer stdout line into partial records that Datadog
# indexes as unparsed text, so the row loses @status_code and @path.
_LOG_DRIVER_LINE_LIMIT_BYTES = 16 * 1024
# Deep enough that the traceback alone passes the limit, as production pool-timeout errors do.
_ROUTE_CALL_DEPTH = 25
_TEST_ORGANIZATION_ID = "o_000000000000000000"


def _raise_from_depth(depth: int) -> None:
    if depth == 0:
        raise RuntimeError("connection pool exhausted")
    _call_deeper(depth - 1)


def _call_deeper(depth: int) -> None:
    # Alternating frames keep the traceback from collapsing into "[Previous line repeated]".
    _raise_from_depth(depth)


def _raw_request_lines(stream: io.StringIO) -> list[tuple[str, dict]]:
    lines = [line for line in stream.getvalue().splitlines() if line]
    records = [(line, json.loads(line)) for line in lines]
    return [(line, record) for line, record in records if record.get("msg", "").startswith("api.raw_request")]


@pytest.fixture(scope="module")
def raw_request_app(real_api_app: FastAPI) -> FastAPI:
    app = real_api_app

    @app.post("/_test_raw_request/raises")
    async def raises() -> None:
        set_request_organization(_TEST_ORGANIZATION_ID, "Test Org")
        _raise_from_depth(_ROUTE_CALL_DEPTH)

    @app.post("/_test_raw_request/database-unavailable")
    async def database_unavailable() -> None:
        set_request_organization(_TEST_ORGANIZATION_ID, "Test Org")
        raise OperationalError(
            "SELECT 1", {}, psycopg.errors.ConnectionFailure("server closed the connection unexpectedly")
        )

    @app.post("/_test_raw_request/returns-500")
    async def returns_500() -> JSONResponse:
        set_request_organization(_TEST_ORGANIZATION_ID, "Test Org")
        return JSONResponse(status_code=500, content={"detail": "failed"})

    @app.post("/_test_raw_request/stream-raises")
    async def stream_raises() -> StreamingResponse:
        set_request_organization(_TEST_ORGANIZATION_ID, "Test Org")

        async def events() -> typing.AsyncIterator[bytes]:
            yield b"data: first\n\n"
            _raise_from_depth(_ROUTE_CALL_DEPTH)

        return StreamingResponse(events(), media_type="text/event-stream")

    return app


class TestRenderedRawRequestLine:
    """Each failed request must reach the log collector as one parseable api.raw_request line."""

    @pytest.mark.parametrize(
        ("path", "client_status", "error_type"),
        [
            ("/_test_raw_request/raises", 500, "builtins.RuntimeError"),
            ("/_test_raw_request/database-unavailable", 503, None),
            ("/_test_raw_request/returns-500", 500, None),
            ("/_test_raw_request/stream-raises", 200, "builtins.RuntimeError"),
        ],
        ids=["unhandled-exception", "database-unavailable", "handled-500", "exception-after-stream-start"],
    )
    def test_api_app_failure_logs_one_line_the_collector_keeps_whole(
        self,
        rendered_log_stream: io.StringIO,
        raw_request_app: FastAPI,
        path: str,
        client_status: int,
        error_type: str | None,
    ) -> None:
        response = TestClient(raw_request_app, raise_server_exceptions=False).post(path)

        assert response.status_code == client_status
        [(line, record)] = _raw_request_lines(rendered_log_stream)
        assert len(line.encode()) <= _LOG_DRIVER_LINE_LIMIT_BYTES
        assert record["level"] == "error"
        assert record["path"] == path
        assert record["status_code"] == client_status
        assert record["organization_id"] == _TEST_ORGANIZATION_ID
        assert record["duration_seconds"] >= 0
        assert record.get("error_type") == error_type


class TestClientDisconnectDuringBodyRead:
    """Request body admission must stay bounded without breaking replay or disconnect handling."""

    @pytest.mark.parametrize(
        (
            "raw_logging_enabled",
            "path",
            "headers",
            "chunks",
            "expected_status",
            "expected_body",
            "expected_receive_count",
        ),
        [
            (True, "/v1/tasks", [(b"content-length", b"5")], [], 413, None, 0),
            (False, "/v1/tasks", [(b"content-length", b"5")], [], 413, None, 0),
            (True, "/v1/tasks", [], [b"abc", b"de"], 413, None, 2),
            (True, "/v1/tasks", [], [b"ab", b"cd"], 200, b"abcd", 2),
            (True, "/v1/tasks", [], [ClientDisconnect()], 499, None, 1),
            (
                False,
                "/api/v1/skyplane/authority/file-delivery",
                [(b"content-length", b"5")],
                [],
                413,
                None,
                0,
            ),
            (
                False,
                "/v1/recipes/seo/backlinks",
                [(b"content-length", b"5"), (b"content-type", b"application/json")],
                [],
                413,
                None,
                0,
            ),
        ],
        ids=[
            "declared-over-limit",
            "declared-over-limit-logging-off",
            "streamed-over-limit",
            "exact-limit",
            "disconnect",
            "skyplane-file-delivery-keeps-global-limit",
            "seo-json-keeps-global-limit",
        ],
    )
    @pytest.mark.asyncio
    async def test_request_body_limit_and_disconnect_behavior(
        self,
        log_mock: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        raw_logging_enabled: bool,
        path: str,
        headers: list[tuple[bytes, bytes]],
        chunks: list[bytes | ClientDisconnect],
        expected_status: int,
        expected_body: bytes | None,
        expected_receive_count: int,
    ) -> None:
        monkeypatch.setattr(request_logging.settings, "MAX_API_REQUEST_BODY_SIZE", 4, raising=False)
        monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", raw_logging_enabled)
        pending = list(chunks)
        receive_count = 0

        async def receive() -> dict[str, object]:
            nonlocal receive_count
            receive_count += 1
            item = pending.pop(0)
            if isinstance(item, ClientDisconnect):
                raise item
            return {"type": "http.request", "body": item, "more_body": bool(pending)}

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": headers,
            "client": ("test", 1),
            "server": ("api.test", 443),
        }
        request = Request(scope.copy(), receive)
        downstream_bodies: list[bytes] = []

        async def call_next(received_request: Request) -> StreamingResponse:
            downstream_bodies.append(await received_request.body())
            return StreamingResponse(iter([b'{"ok":true}']), media_type="application/json")

        response = await log_raw_request_middleware(request, call_next)

        assert response.status_code == expected_status
        assert downstream_bodies == ([] if expected_body is None else [expected_body])
        assert receive_count == expected_receive_count

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "headers"),
        [
            ("/api/v1/triggers/etr_1/events", []),
            ("/api/v1/triggers/etr_1/standard-webhook-events", []),
            ("/api/v1/app-events/example_app", []),
            ("/api/v1/ad-attribution/withdraw", []),
            ("/api/v1/stripe_webhook", []),
            ("/api/v1/email/inbound/ec_1", []),
            ("/api/v1/email/sns-inbound", []),
            ("/api/v1/internal/gmail/inbox", []),
            ("/api/v1/internal/gmail/attachment", []),
            ("/api/v1/internal/gmail/native/inbox", []),
            ("/api/v1/internal/gmail/native/attachment", []),
            ("/api/v1/internal/gmail/native/organize", []),
            ("/api/v1/internal/gmail/send", []),
            ("/api/v1/internal/gmail/organize", []),
            ("/api/v1/internal/gmail/trigger-read", []),
            ("/api/v1/clerk-webhook", []),
            ("/api/v1/csp-report", []),
            ("/api/v1/email/resend-webhook", []),
            ("/api/v1/email/unsubscribe", []),
            ("/v1/browser_sessions/pbs_test/action_logs", []),
            ("/api/v1/eval/browser-sessions/pbs_test/artifacts", []),
            ("/api/v1/skyplane/authority/session", []),
            ("/v1/recipes/seo/backlinks", [(b"content-type", b"multipart/form-data; boundary=test")]),
        ],
        ids=[
            "signed-trigger",
            "sender-signed-trigger",
            "app-event",
            "ad-withdrawal",
            "stripe",
            "inbound-email",
            "sns-inbound-email",
            "gmail-inbox",
            "gmail-attachment",
            "gmail-native-inbox",
            "gmail-native-attachment",
            "gmail-native-organize",
            "gmail-send",
            "gmail-organize",
            "gmail-trigger-read",
            "clerk",
            "csp-report",
            "resend",
            "unsubscribe",
            "action-logs",
            "eval-ingest",
            "skyplane",
            "seo-multipart",
        ],
    )
    async def test_route_owned_body_when_logging_disabled_still_calls_downstream(
        self,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        headers: list[tuple[bytes, bytes]],
    ) -> None:
        monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", False)
        receive_count = 0

        async def receive() -> dict[str, object]:
            nonlocal receive_count
            receive_count += 1
            raise AssertionError("middleware must not consume the route-owned stream")

        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": headers,
                "client": ("test", 1),
                "server": ("api.test", 443),
            },
            receive,
        )
        sentinel = Response(status_code=204)
        downstream_requests: list[Request] = []

        async def call_next(received_request: Request) -> Response:
            downstream_requests.append(received_request)
            return sentinel

        response = await log_raw_request_middleware(request, call_next)

        assert response is sentinel
        assert downstream_requests == [request]
        assert receive_count == 0


class TestRawRequestLogLevel:
    """Only 4xx rows that call for action share the warn tier; 404/405 are routine and log at info."""

    @pytest.mark.parametrize(("path", "status_code"), [("/missing", 404), ("/post-only", 405)])
    def test_not_found_and_method_not_allowed_log_at_info(
        self, log_mock: MagicMock, path: str, status_code: int
    ) -> None:
        response = TestClient(_make_app()).get(path)

        assert response.status_code == status_code
        log_mock.info.assert_called_once()
        assert log_mock.info.call_args.args[0] == "api.raw_request"
        assert log_mock.info.call_args.kwargs["status_code"] == status_code
        log_mock.warning.assert_not_called()

    @pytest.mark.parametrize(("path", "status_code"), [("/payment-required", 402), ("/protected", 403)])
    def test_actionable_client_errors_still_log_at_warning(
        self, log_mock: MagicMock, path: str, status_code: int
    ) -> None:
        response = TestClient(_make_app()).get(path)

        assert response.status_code == status_code
        log_mock.warning.assert_called_once()
        assert log_mock.warning.call_args.args[0] == "api.raw_request"
        assert log_mock.warning.call_args.kwargs["status_code"] == status_code
        log_mock.info.assert_not_called()


@pytest.mark.parametrize("status_code", [200, 403, 500])
@pytest.mark.parametrize(
    "recovery_header", ["X-Ember-Credential-Recovery-Token", "X-Copilot-Credential-Recovery-Token"]
)
def test_ember_recovery_capabilities_never_enter_request_logs(
    log_mock: MagicMock, monkeypatch: pytest.MonkeyPatch, status_code: int, recovery_header: str
) -> None:
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS_SUCCESSFUL_READS", True)
    app = _make_app()
    recovery_proof = "a" * 64
    selection_token = "synthetic-selection-capability"

    @app.get("/v1/workflow/copilot/chat-history")
    async def history() -> dict:
        if status_code == 403:
            raise HTTPException(status_code=403, detail="Forbidden")
        if status_code == 500:
            raise RuntimeError("Synthetic history failure")
        return {"pending_credential_requests": [{"resume_token": selection_token, "turn_id": "turn"}]}

    response = TestClient(app, raise_server_exceptions=False).get(
        "/v1/workflow/copilot/chat-history",
        headers={recovery_header: recovery_proof, "X-Request-ID": "request"},
    )
    assert response.status_code == status_code
    logger = log_mock.info if status_code == 200 else log_mock.warning if status_code == 403 else log_mock.error
    logger.assert_called_once()
    fields = logger.call_args.kwargs
    assert fields["headers"]["x-request-id"] == "request"
    assert recovery_header.lower() not in fields["headers"]
    assert recovery_proof not in str(log_mock.mock_calls)
    assert selection_token not in str(log_mock.mock_calls)
    if status_code == 200:
        assert response.json()["pending_credential_requests"][0]["resume_token"] == selection_token
        assert json.loads(fields["response_body"])["pending_credential_requests"] == REDACTED


def test_structured_recovery_capabilities_are_redacted_without_masking_turn_identity() -> None:
    assert redact_sensitive_fields(
        {
            "headers": {"X-Copilot-Credential-Recovery-Token": "synthetic-proof"},
            "credential_recovery_token": "synthetic-proof",
            "resume_token": "synthetic-selection",
            "turn_id": "turn",
        }
    ) == {
        "headers": {"X-Copilot-Credential-Recovery-Token": REDACTED},
        "credential_recovery_token": REDACTED,
        "resume_token": REDACTED,
        "turn_id": "turn",
    }
