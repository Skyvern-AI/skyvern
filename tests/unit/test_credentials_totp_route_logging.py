import json
from datetime import UTC, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog.testing
from fastapi import HTTPException, Response
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.routes import credentials
from skyvern.forge.sdk.routes.routers import legacy_base_router
from skyvern.forge.sdk.schemas.credentials import Credential, CredentialType, CredentialVaultType, TotpType
from skyvern.forge.sdk.schemas.task_v2 import TaskV2Status
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.schemas.totp_codes import OTPType, RawTOTPCode, TOTPCodeCreate
from skyvern.forge.sdk.services.credential.custom_credential_vault_service import CustomCredentialNotConfiguredError
from skyvern.services.otp_service import OTPValue
from tests.unit._otp_route_fakes import matched_route_request
from tests.unit.shared_route_app import shared_route_app


@pytest.fixture(autouse=True)
def _oss_agent_function(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials.app, "AGENT_FUNCTION", AgentFunction())


def _raw_row(totp_code_id: str = "otp_raw") -> RawTOTPCode:
    return RawTOTPCode(
        totp_code_id=totp_code_id,
        totp_identifier="qa-email-otp@example.test",
        organization_id="o_test",
        content="Long email body requesting OTP for the account.",
        task_id=None,
        workflow_id=None,
        workflow_run_id=None,
        source=None,
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        expired_at=None,
    )


def _database_with_otp_create(
    create_otp_code: AsyncMock, create_raw_otp_code: AsyncMock | None = None
) -> SimpleNamespace:
    otp = SimpleNamespace(create_otp_code=create_otp_code, create_raw_otp_code=create_raw_otp_code or AsyncMock())
    return SimpleNamespace(otp=otp)


def _assert_raw_values_not_logged(logs: list[dict[str, object]], *raw_values: str) -> None:
    for record in logs:
        record_repr = repr(record)
        for raw_value in raw_values:
            assert raw_value not in record_repr
            for value in record.values():
                assert raw_value not in str(value)


@pytest.mark.asyncio
async def test_send_totp_code_save_log_redacts_identifier_and_normalizes_email_for_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_identifier = " QA-Email-OTP@Example.Test "
    raw_content = "135790"
    create_otp_code = AsyncMock(return_value=SimpleNamespace(totp_code_id="otp_1"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code))

    with structlog.testing.capture_logs() as logs:
        result = await credentials.send_totp_code(
            TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
            curr_org=SimpleNamespace(organization_id="o_test"),
        )

    assert result.totp_code_id == "otp_1"
    save_log = next((r for r in logs if r.get("event") == "Saving OTP code"), None)
    assert save_log is not None
    assert save_log["totp_identifier"] == "[REDACTED_OTP_IDENTIFIER]"
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content)

    create_otp_code.assert_awaited_once()
    assert create_otp_code.await_args is not None
    storage_kwargs = create_otp_code.await_args.kwargs
    assert storage_kwargs["totp_identifier"] == "qa-email-otp@example.test"
    assert storage_kwargs["content"] == raw_content
    assert storage_kwargs["code"] == raw_content

    strict_calls: list[dict[str, object]] = []

    async def create_strict_otp_code(**kwargs: object) -> SimpleNamespace:
        strict_calls.append(kwargs)
        return SimpleNamespace(totp_code_id="otp_strict")

    strict_task = SimpleNamespace(
        task_id="tsk_test",
        organization_id="o_test",
        workflow_run_id=None,
        otp_request_id="otpr_test",
        status=TaskStatus.running,
    )
    strict_request = matched_route_request("/v1/otp-bound/credentials/totp", otp_bound=True)
    monkeypatch.setattr(
        credentials.app,
        "DATABASE",
        SimpleNamespace(
            otp=SimpleNamespace(
                create_otp_code=create_strict_otp_code,
                create_otp_code_if_new=create_strict_otp_code,
                create_raw_otp_code=AsyncMock(),
            ),
            tasks=SimpleNamespace(get_task=AsyncMock(return_value=strict_task)),
        ),
    )
    strict_result = await credentials.send_totp_code(
        TOTPCodeCreate(
            totp_identifier=raw_identifier,
            content=raw_content,
            task_id="tsk_test",
            otp_request_id="otpr_test",
        ),
        curr_org=SimpleNamespace(organization_id="o_test"),
        request=strict_request,
    )

    assert strict_result.totp_code_id == "otp_strict"
    assert len(strict_calls) == 1
    assert strict_calls[0]["otp_request_id"] == "otpr_test"

    strict_task.status = TaskStatus.completed
    with pytest.raises(HTTPException, match="terminal"):
        await credentials.send_totp_code(
            TOTPCodeCreate(
                totp_identifier=raw_identifier,
                content=raw_content,
                task_id="tsk_test",
                otp_request_id="otpr_test",
            ),
            curr_org=SimpleNamespace(organization_id="o_test"),
            request=strict_request,
        )

    strict_task.status = TaskStatus.running
    with pytest.raises(HTTPException, match="expired"):
        await credentials.send_totp_code(
            TOTPCodeCreate(
                totp_identifier=raw_identifier,
                content=raw_content,
                task_id="tsk_test",
                otp_request_id="otpr_test",
                expired_at=datetime(2020, 1, 1, tzinfo=UTC),
            ),
            curr_org=SimpleNamespace(organization_id="o_test"),
            request=strict_request,
        )

    monkeypatch.setattr(credentials, "parse_otp_login", AsyncMock(return_value=None))
    with pytest.raises(HTTPException, match="parseable"):
        await credentials.send_totp_code(
            TOTPCodeCreate(
                totp_identifier=raw_identifier,
                content="This marked delivery has no parseable verification code.",
                task_id="tsk_test",
                otp_request_id="otpr_test",
            ),
            curr_org=SimpleNamespace(organization_id="o_test"),
            request=strict_request,
        )
    assert len(strict_calls) == 1

    strict_task_v2 = SimpleNamespace(
        observer_cruise_id="tsk_v2_test",
        workflow_run_id="wr_v2_test",
        otp_request_id="otpr_v2_test",
        status=TaskV2Status.running,
    )
    strict_workflow_run = SimpleNamespace(
        workflow_run_id="wr_v2_test",
        workflow_id="wf_v2_test",
        otp_request_id="otpr_v2_test",
        status=TaskStatus.running,
    )
    credentials.app.DATABASE.tasks.get_task.return_value = None
    credentials.app.DATABASE.observer = SimpleNamespace(get_task_v2=AsyncMock(return_value=strict_task_v2))
    credentials.app.DATABASE.workflow_runs = SimpleNamespace(
        get_workflow_run=AsyncMock(return_value=strict_workflow_run)
    )
    await credentials.send_totp_code(
        TOTPCodeCreate(
            totp_identifier=raw_identifier,
            content=raw_content,
            task_id="tsk_v2_test",
            otp_request_id="otpr_v2_test",
        ),
        curr_org=SimpleNamespace(organization_id="o_test"),
        request=strict_request,
    )
    assert len(strict_calls) == 2
    assert strict_calls[1]["task_id"] is None
    assert strict_calls[1]["workflow_run_id"] == "wr_v2_test"


@pytest.mark.asyncio
async def test_send_totp_code_preserves_phone_identifier_for_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone_identifier = "+1 (555) 555-0123"
    create_otp_code = AsyncMock(return_value=SimpleNamespace(totp_code_id="otp_1"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code))

    await credentials.send_totp_code(
        TOTPCodeCreate(totp_identifier=phone_identifier, content="135790"),
        curr_org=SimpleNamespace(organization_id="o_test"),
    )

    assert create_otp_code.await_args is not None
    assert create_otp_code.await_args.kwargs["totp_identifier"] == phone_identifier


@pytest.mark.asyncio
async def test_send_totp_code_auto_detects_long_content_despite_submitted_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_content = "Follow https://example.test/verify?token=example to finish signing in."
    magic_link = "https://example.test/verify?token=example"
    create_otp_code = AsyncMock(return_value=SimpleNamespace(totp_code_id="otp_1"))

    async def detect_otp(
        _content: str,
        _organization_id: str,
        enforced_otp_type: OTPType | None = None,
    ) -> OTPValue | None:
        if enforced_otp_type is not None:
            return None
        return OTPValue(value=magic_link, type=OTPType.MAGIC_LINK)

    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code))
    monkeypatch.setattr(credentials, "parse_otp_login", detect_otp)

    result = await credentials.send_totp_code(
        TOTPCodeCreate(
            totp_identifier="qa-email-otp@example.test",
            content=raw_content,
            type=OTPType.TOTP,
        ),
        curr_org=SimpleNamespace(organization_id="o_test"),
    )

    assert result.totp_code_id == "otp_1"
    assert create_otp_code.await_args is not None
    storage_kwargs = create_otp_code.await_args.kwargs
    assert storage_kwargs["code"] == magic_link
    assert storage_kwargs["otp_type"] == OTPType.MAGIC_LINK


@pytest.mark.asyncio
async def test_send_totp_code_infers_short_content_type_despite_submitted_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_otp_code = AsyncMock(return_value=SimpleNamespace(totp_code_id="otp_1"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code))

    result = await credentials.send_totp_code(
        TOTPCodeCreate(
            totp_identifier="qa-email-otp@example.test",
            content="135790",
            type=OTPType.MAGIC_LINK,
        ),
        curr_org=SimpleNamespace(organization_id="o_test"),
    )

    assert result.totp_code_id == "otp_1"
    assert create_otp_code.await_args is not None
    storage_kwargs = create_otp_code.await_args.kwargs
    assert storage_kwargs["code"] == "135790"
    assert storage_kwargs["otp_type"] == OTPType.TOTP


@pytest.mark.asyncio
async def test_send_totp_code_parse_failure_log_redacts_identifier_and_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_identifier = "qa-email-otp@example.test"
    raw_content = "Use 135790 to finish sign in for qa-email-otp@example.test."
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock(return_value=_raw_row("otp_raw"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code, create_raw_otp_code))
    monkeypatch.setattr(credentials, "parse_otp_login", AsyncMock(return_value=None))

    with structlog.testing.capture_logs() as logs:
        response = await credentials.send_totp_code(
            TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
            curr_org=SimpleNamespace(organization_id="o_test"),
        )

    assert response.status_code == 200
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_awaited_once()
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content, "135790")


@pytest.mark.asyncio
async def test_send_totp_code_insufficient_credits_returns_402_when_raw_content_over_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_identifier = "relay@example.test"
    raw_content = "Long relayed message without a verification code."
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock()
    llm_handler = AsyncMock()
    charge = AsyncMock()
    monkeypatch.setattr(
        credentials.app,
        "DATABASE",
        _database_with_otp_create(create_otp_code, create_raw_otp_code),
    )
    monkeypatch.setattr(
        credentials.app,
        "AGENT_FUNCTION",
        SimpleNamespace(
            workflow_folders_restricted=AsyncMock(return_value=False),
            credential_folders_restricted=AsyncMock(return_value=False),
            has_sufficient_credit_for_otp_parse=AsyncMock(return_value=False),
            charge_for_otp_parse=charge,
        ),
    )
    monkeypatch.setattr(credentials.app, "SECONDARY_LLM_API_HANDLER", llm_handler)
    monkeypatch.setattr(credentials.settings, "TOTP_RAW_CONTENT_MAX_LENGTH", 10)

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(HTTPException) as exc_info:
            await credentials.send_totp_code(
                TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
                curr_org=SimpleNamespace(organization_id="o_test"),
            )

    assert exc_info.value.status_code == 402
    assert exc_info.value.detail == "Insufficient credits to parse OTP content"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert all(record.get("event") != "Failed to parse otp login" for record in logs)
    assert any(record.get("event") == "Skipping OTP parse; organization has insufficient credits" for record in logs)
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content)
    llm_handler.assert_not_awaited()
    charge.assert_not_awaited()
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_totp_code_insufficient_credits_persists_raw_within_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_identifier = "relay@example.test"
    raw_content = "Long relayed message without a verification code."
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock(return_value=_raw_row("otp_raw"))
    llm_handler = AsyncMock()
    charge = AsyncMock()
    monkeypatch.setattr(
        credentials.app,
        "DATABASE",
        _database_with_otp_create(create_otp_code, create_raw_otp_code),
    )
    monkeypatch.setattr(
        credentials.app,
        "AGENT_FUNCTION",
        SimpleNamespace(
            workflow_folders_restricted=AsyncMock(return_value=False),
            credential_folders_restricted=AsyncMock(return_value=False),
            has_sufficient_credit_for_otp_parse=AsyncMock(return_value=False),
            charge_for_otp_parse=charge,
        ),
    )
    monkeypatch.setattr(credentials.app, "SECONDARY_LLM_API_HANDLER", llm_handler)

    with structlog.testing.capture_logs() as logs:
        response = await credentials.send_totp_code(
            TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
            curr_org=SimpleNamespace(organization_id="o_test"),
        )

    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["totp_code_id"] == "otp_raw"
    assert body["status"] == "raw_pending"
    assert body["code"] == ""
    assert all(record.get("event") != "Failed to parse otp login" for record in logs)
    assert any(record.get("event") == "Skipping OTP parse; organization has insufficient credits" for record in logs)
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content)
    llm_handler.assert_not_awaited()
    charge.assert_not_awaited()
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_awaited_once()


def test_send_totp_code_openapi_declares_200_totp_code_and_402_no_202(monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi_app = shared_route_app(monkeypatch)
    totp_route = next(
        route for route in fastapi_app.routes if isinstance(route, APIRoute) and route.path == "/v1/credentials/totp"
    )

    responses = get_openapi(title="totp", version="0", routes=[totp_route])["paths"]["/v1/credentials/totp"]["post"][
        "responses"
    ]
    assert responses["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/TOTPCode")
    assert "202" not in responses
    assert responses["402"]["description"] == "Insufficient credits to parse OTP content"

    legacy_route = next(route for route in legacy_base_router.routes if route.path == "/totp")
    assert 202 not in legacy_route.responses
    assert legacy_route.responses[402]["description"] == "Insufficient credits to parse OTP content"


@pytest.mark.asyncio
async def test_send_totp_code_parser_exception_log_redacts_raw_exception_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_identifier = "qa-email-otp@example.test"
    raw_content = "Email body says OTP 246810 for qa-email-otp@example.test."
    create_otp_code = AsyncMock()
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code))

    async def parse_otp_login_raises(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"parser saw {raw_content} for {raw_identifier}")

    monkeypatch.setattr(credentials, "parse_otp_login", parse_otp_login_raises)

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(HTTPException) as exc_info:
            await credentials.send_totp_code(
                TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
                curr_org=SimpleNamespace(organization_id="o_test"),
            )

    # A raised parser is a backend/dependency failure, not bad caller input, so the
    # endpoint returns a retryable 502 with a static detail that never echoes the payload.
    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "OTP extraction is temporarily unavailable. Please retry in a few minutes."
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert raw_identifier not in str(exc_info.value)
    assert raw_content not in str(exc_info.value)
    assert "246810" not in str(exc_info.value)
    create_otp_code.assert_not_awaited()

    error_log = next((r for r in logs if r.get("event") == "Failed to parse otp login"), None)
    assert error_log is not None
    assert error_log["organization_id"] == "o_test"
    assert error_log["totp_identifier"] == "[REDACTED_OTP_IDENTIFIER]"
    assert error_log["content_length"] == len(raw_content)
    assert error_log["exception_type"] == "RuntimeError"
    assert "content" not in error_log
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content, "246810")


@pytest.mark.asyncio
async def test_send_totp_code_off_schema_llm_response_yields_200_not_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.services import otp_service

    raw_identifier = "qa-email-otp@example.test"
    raw_content = "Long email body requesting OTP 424242 for qa-email-otp@example.test."
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock(return_value=_raw_row("otp_raw"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code, create_raw_otp_code))

    async def off_schema_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"otp_type": "totp", "otp_value": "424242"}

    monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", off_schema_handler, raising=False)

    with structlog.testing.capture_logs() as logs:
        response = await credentials.send_totp_code(
            TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
            curr_org=SimpleNamespace(organization_id="o_test"),
        )

    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["totp_code_id"] == "otp_raw"
    assert body["status"] == "raw_pending"
    assert body["code"] == ""
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_awaited_once()
    _assert_raw_values_not_logged(logs, raw_identifier, raw_content, "424242")


@pytest.mark.asyncio
async def test_send_totp_code_raw_fallback_body_validates_vendored_totp_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.client.types.totp_code import TotpCode as VendoredTotpCode

    raw_identifier = "qa-email-otp@example.test"
    raw_content = "Long email body requesting OTP for the account."
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock(return_value=_raw_row("otp_raw"))
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code, create_raw_otp_code))
    monkeypatch.setattr(credentials, "parse_otp_login", AsyncMock(return_value=None))

    response = await credentials.send_totp_code(
        TOTPCodeCreate(totp_identifier=raw_identifier, content=raw_content),
        curr_org=SimpleNamespace(organization_id="o_test"),
    )

    assert response.status_code == 200
    body = json.loads(response.body)
    parsed = VendoredTotpCode.model_validate(body)
    assert parsed.totp_code_id == "otp_raw"
    assert parsed.code == ""
    assert parsed.claimed_by_task_id is None
    assert parsed.claimed_by_workflow_run_id is None
    assert parsed.claimed_at is None
    assert parsed.rejected_at is None
    assert (parsed.model_extra or {})["status"] == "raw_pending"
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_totp_code_parse_miss_over_cap_stays_400(monkeypatch: pytest.MonkeyPatch) -> None:
    create_otp_code = AsyncMock()
    create_raw_otp_code = AsyncMock()
    monkeypatch.setattr(credentials.app, "DATABASE", _database_with_otp_create(create_otp_code, create_raw_otp_code))
    parsed_contents: list[str] = []

    async def parse_miss(content: str, organization_id: str) -> None:
        parsed_contents.append(content)

    monkeypatch.setattr(credentials, "parse_otp_login", parse_miss)
    monkeypatch.setattr(credentials.settings, "TOTP_RAW_CONTENT_MAX_LENGTH", 12)

    with pytest.raises(HTTPException) as exc_info:
        await credentials.send_totp_code(
            TOTPCodeCreate(totp_identifier="otp@example.test", content="x" * 13),
            curr_org=SimpleNamespace(organization_id="o_test"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Failed to parse otp login"
    assert parsed_contents == ["x" * 12]
    create_otp_code.assert_not_awaited()
    create_raw_otp_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_totp_code_preview_refuses_unconfigured_custom_vault_without_error_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    credential = Credential(
        credential_id="cred_unconfigured_custom",
        organization_id="o_test",
        name="Login",
        vault_type=CredentialVaultType.CUSTOM,
        item_id="item_test",
        credential_type=CredentialType.PASSWORD,
        username="user_test",
        totp_type=TotpType.AUTHENTICATOR,
        card_last4=None,
        card_brand=None,
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        credentials.app,
        "DATABASE",
        SimpleNamespace(credentials=SimpleNamespace(get_credential=AsyncMock(return_value=credential))),
    )
    monkeypatch.setattr(
        credentials,
        "_get_credential_vault_service",
        AsyncMock(
            return_value=SimpleNamespace(
                get_credential_item=AsyncMock(side_effect=CustomCredentialNotConfiguredError("o_test"))
            )
        ),
    )

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(HTTPException) as exc_info:
            await credentials.get_credential_totp_code(
                response=Response(),
                credential_id=credential.credential_id,
                current_org=SimpleNamespace(organization_id="o_test"),
            )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Custom credential service is not configured for this organization"
    assert not [record for record in logs if record.get("log_level") == "error"]
