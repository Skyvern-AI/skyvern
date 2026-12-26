from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.requests import Request

from skyvern.forge.api_app import create_api_app, format_validation_errors


class _ModelWithBodySegment(BaseModel):
    """Model that will produce 'body' in error loc when used with FastAPI-style validation."""

    email: str


class TestFormatValidationErrors:
    """Tests for format_validation_errors in api_app.py."""

    def test_fallback_message_when_no_errors(self) -> None:
        """When error_messages list is empty, a friendly fallback is returned.

        This is practically unreachable with real ValidationErrors, but we
        verify the fallback path by mocking.
        """
        mock_exc = MagicMock(spec=ValidationError)
        mock_exc.errors.return_value = []
        result = format_validation_errors(mock_exc)
        assert result == "A validation error occurred. Please check your input and try again."

    def test_body_only_loc_is_filtered(self) -> None:
        """When loc contains only 'body', it is fully filtered and just the message is shown."""
        mock_exc = MagicMock(spec=ValidationError)
        mock_exc.errors.return_value = [
            {"loc": ("body",), "msg": "Invalid request body", "type": "value_error"},
        ]
        result = format_validation_errors(mock_exc)
        assert result == "Invalid request body"

    def test_body_and_field_in_loc(self) -> None:
        """When loc is ('body', 'field_name'), 'body' is filtered, keeping 'field_name'."""
        mock_exc = MagicMock(spec=ValidationError)
        mock_exc.errors.return_value = [
            {"loc": ("body", "email"), "msg": "field required", "type": "value_error.missing"},
        ]
        result = format_validation_errors(mock_exc)
        assert result == "email: field required"
        assert "body" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/credentials/cred_x/passkey", "/api/v1/triggers/etr_x"])
async def test_request_validation_handler_does_not_echo_input(path: str) -> None:
    secret_input = "submitted-private-key-material"
    secret_context = "submitted-context-material"
    exc = RequestValidationError(
        [
            {
                "type": "value_error",
                "loc": ("body", "credential", "secret_value"),
                "msg": "Value error, invalid secret value",
                "input": secret_input,
                "ctx": {"error": ValueError(secret_context), "submitted": secret_context},
            }
        ]
    )
    app = create_api_app()

    handler = app.exception_handlers[RequestValidationError]
    request = MagicMock(spec=Request)
    request.url.path = path
    response = await handler(request, exc)
    response_body = json.loads(response.body)

    assert response.status_code == 422
    assert secret_input not in response.body.decode()
    assert secret_context not in response.body.decode()
    assert isinstance(response_body["detail"], list)
    assert response_body == {
        "detail": [
            {
                "loc": ["body", "credential", "secret_value"],
                "msg": "Value error, invalid secret value",
                "type": "value_error",
            }
        ]
    }


@pytest.mark.asyncio
async def test_request_validation_handler_preserves_input_for_non_credential_routes() -> None:
    echoed_input = "workflow-parameter-value"
    exc = RequestValidationError(
        [
            {
                "type": "less_than",
                "loc": ("body", "parameters", "count"),
                "msg": "Input should be less than 3",
                "input": echoed_input,
                "ctx": {"lt": 3},
            }
        ]
    )
    app = create_api_app()

    handler = app.exception_handlers[RequestValidationError]
    request = MagicMock(spec=Request)
    request.url.path = "/v1/workflows"
    response = await handler(request, exc)
    response_body = json.loads(response.body)

    assert response.status_code == 422
    detail = response_body["detail"][0]
    assert detail["input"] == echoed_input
    assert detail["ctx"] == {"lt": 3}
