"""Tests for skyvern.services.otp_service — MFA key detection and TOTP extraction."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pyotp
import pytest
import structlog.testing

from skyvern.exceptions import FailedToGetTOTPVerificationCode, NoTOTPVerificationCodeFound
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.forge_log import add_log_context, escape_reserved_log_keys
from skyvern.forge.sdk.schemas.totp_codes import OTPType
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.forge.sdk.workflow.models.parameter import (
    CredentialParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.services import otp_service
from skyvern.services.otp_service import (
    MagicLinkSurfacing,
    OTPValue,
    _clean_url,
    _get_otp_value_from_db,
    _get_otp_value_from_url,
    _is_mfa_like_parameter_key,
    extract_totp_from_navigation_inputs,
    has_credential_totp_candidate,
    parse_otp_login,
    poll_otp_value,
    resolve_otp_value,
    try_generate_totp_from_credential,
)
from tests.unit.scoped_asyncio import ScopedAsyncio


@pytest.mark.asyncio
async def test_payload_otp_inspection_is_pure_and_resolution_registers_selected_value() -> None:
    context = SkyvernContext(task_id="task-payload")
    task = SimpleNamespace(task_id=context.task_id, navigation_payload={"otp_code": "ABCDEF", "mfa_code": "SECOND"})
    with skyvern_context.scoped(context):
        assert [value.value for value in otp_service.iter_totp_from_navigation_inputs(task.navigation_payload)] == [
            "ABCDEF",
            "SECOND",
        ]
        assert otp_service.has_otp_source(task)
        assert not context.runtime_secret_values
        resolved = await resolve_otp_value(task)
        assert resolved is not None and resolved.value == "ABCDEF"
        assert context.runtime_secret_values == {"ABCDEF"}


class TestIsMfaLikeParameterKey:
    """_is_mfa_like_parameter_key should match OTP *code* keys but reject metadata keys."""

    @pytest.mark.parametrize(
        "key",
        [
            "otp_code",
            "mfa_code",
            "verification_code",
            "otp",
            "mfa",
            "verification",
            "OTP_CODE",
            "MFA_Code",
        ],
    )
    def test_matches_actual_otp_code_keys(self, key: str) -> None:
        assert _is_mfa_like_parameter_key(key) is True

    @pytest.mark.parametrize(
        "key",
        [
            # The root-cause bug: totp_identifier contains "otp" but is metadata
            "totp_identifier",
            "totp_url",
            "totp_secret",
            "totp_seed",
            "otp_identifier",
            "mfa_secret_key",
            "verification_url",
            # Unrelated keys
            "username",
            "password",
            "email",
            "url",
        ],
    )
    def test_rejects_metadata_and_unrelated_keys(self, key: str) -> None:
        assert _is_mfa_like_parameter_key(key) is False


class TestExtractTotpFromNavigationInputs:
    """extract_totp_from_navigation_inputs should only return actual OTP codes."""

    def test_untyped_short_numeric_value_defaults_to_totp(self) -> None:
        assert OTPValue(value="123456").get_otp_type() == OTPType.TOTP

    def test_returns_none_for_empty_dict(self) -> None:
        assert extract_totp_from_navigation_inputs({}) is None

    def test_extracts_otp_code_from_payload(self) -> None:
        payload = {"otp_code": "123456"}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "123456"
        assert result.get_otp_type() == OTPType.TOTP

    def test_ignores_unresolved_totp_placeholder(self) -> None:
        payload = {"credentials": {"totp": "placeholder_Xz8q_totp"}}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is None

    def test_extracts_inline_otp_from_totp_key(self) -> None:
        payload = {"totp": "123456"}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "123456"
        assert result.get_otp_type() == OTPType.TOTP

    def test_continues_past_placeholder_to_legitimate_inline_code(self) -> None:
        """A skipped placeholder must not abort traversal when a real code is also present."""
        payload = {"totp": "placeholder_Xz8q_totp", "otp_code": "246810"}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "246810"

    def test_extracts_magic_link_from_payload(self) -> None:
        payload = {"verification_code": "https://example.com/login/magic?token=abc123"}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "https://example.com/login/magic?token=abc123"
        assert result.get_otp_type() == OTPType.MAGIC_LINK

    def test_ignores_totp_identifier_key(self) -> None:
        """The core bug: totp_identifier value must NOT be returned as OTP code."""
        payload = {
            "totp_identifier": "2fa.00000000-0000-0000-0000-000000000000.wpid_000000000000000000",
            "totp_url": "https://example.com/totp",
        }
        result = extract_totp_from_navigation_inputs(payload)
        assert result is None

    def test_extracts_code_even_with_metadata_keys_present(self) -> None:
        """When both metadata and code keys exist, only the code value is returned."""
        payload = {
            "totp_identifier": "2fa.ab4a9cf0-xxx",
            "otp_code": "654321",
        }
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "654321"

    def test_extracts_mfa_code_from_nested_dict(self) -> None:
        payload = {"data": {"mfa_code": "789012"}}
        result = extract_totp_from_navigation_inputs(payload)
        assert result is not None
        assert result.value == "789012"

    def test_returns_none_for_only_metadata_keys(self) -> None:
        payload = {
            "totp_identifier": "user@example.com",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }
        result = extract_totp_from_navigation_inputs(payload)
        assert result is None


class TestResolveOtpValuePlaceholderFallthrough:
    """resolve_otp_value must not let an unresolved payload placeholder short-circuit resolution."""

    @pytest.mark.asyncio
    async def test_unresolved_placeholder_payload_falls_through_to_credential(self) -> None:
        """End-to-end with the real extractor: a placeholder-only payload resolves through
        credential-backed TOTP instead of being returned as an inline verification code."""
        task = SimpleNamespace(
            task_id="tsk_test",
            otp_request_id=None,
            workflow_run_id="wr_test",
            organization_id="o_test",
            totp_verification_url="https://example.com/webhook",
            totp_identifier=None,
            navigation_payload={"credentials": {"totp": "placeholder_Xz8q_totp"}},
        )
        credential_value = OTPValue(value="424242", type=OTPType.TOTP)
        with (
            patch(
                "skyvern.services.otp_service.try_generate_totp_from_credential",
                return_value=credential_value,
            ) as credential,
            patch("skyvern.services.otp_service.poll_otp_value", new=AsyncMock()) as poll,
        ):
            result = await resolve_otp_value(task)

        assert result is credential_value
        credential.assert_called_once_with("wr_test", None)
        poll.assert_not_called()

    @pytest.mark.asyncio
    async def test_ordinary_input_dict_falls_through_to_polling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An ordinary run input dict with a placeholder `totp` is not a credential.

        With the real credential lookup running against a realistic registration shape,
        the ordinary dict must fall through to polling (awaited once) rather than being
        resolved as a credential-backed TOTP and short-circuiting resolution.
        """
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "111111")
        fake_context = _FakeWorkflowRunContext(
            values={"user_input": {"totp": "tot_x"}},
            secrets={"tot_x_value": _VALID_TOTP_SEED},
            parameters={"user_input": _ordinary_workflow_parameter("user_input")},
        )
        fake_app = SimpleNamespace(
            WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
                get_workflow_run_context=lambda _wr_id: fake_context,
                has_workflow_run_context=lambda _wr_id: True,
            ),
            DATABASE=SimpleNamespace(
                workflow_runs=SimpleNamespace(get_workflow_run=AsyncMock(return_value=None)),
            ),
        )
        monkeypatch.setattr(otp_service, "app", fake_app)

        task = SimpleNamespace(
            task_id="tsk_test",
            otp_request_id=None,
            url="https://example.com/login",
            workflow_run_id="wr_test",
            organization_id="o_test",
            totp_verification_url="https://example.com/webhook",
            totp_identifier=None,
            navigation_payload={},
        )
        polled = OTPValue(value="424242", type=OTPType.TOTP)
        poll = AsyncMock(return_value=polled)
        monkeypatch.setattr(otp_service, "poll_otp_value", poll)

        with skyvern_context.scoped(_scoped_context(active=None)):
            result = await resolve_otp_value(task)

        assert result is polled
        poll.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unlinked_credential_falls_through_to_polling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SKY-15181 end to end: a block with a webhook and no linked credential must poll, even
        though the run context holds the login block's TOTP-bearing credential (still active)."""
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "111111")
        fake_context = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u", "password": "p", "totp": "tot_b"}},
            secrets={"tot_b_value": _VALID_TOTP_SEED},
        )
        fake_app = SimpleNamespace(
            WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
                get_workflow_run_context=lambda _wr_id: fake_context,
                has_workflow_run_context=lambda _wr_id: True,
            ),
            DATABASE=SimpleNamespace(
                workflow_runs=SimpleNamespace(get_workflow_run=AsyncMock(return_value=None)),
            ),
        )
        monkeypatch.setattr(otp_service, "app", fake_app)

        task = SimpleNamespace(
            task_id="tsk_test",
            otp_request_id=None,
            url="https://example.com/login",
            workflow_run_id="wr_test",
            organization_id="o_test",
            totp_verification_url="https://example.com/email-otp-webhook",
            totp_identifier=None,
            navigation_payload={},
        )
        polled = OTPValue(value="654321", type=OTPType.TOTP)
        poll = AsyncMock(return_value=polled)
        monkeypatch.setattr(otp_service, "poll_otp_value", poll)

        with skyvern_context.scoped(_scoped_context(active="credentials")):
            result = await resolve_otp_value(task, allowed_credential_parameter_keys=[])

        assert result is polled
        poll.assert_awaited_once()


class TestResolveOtpValueExpectedOtpTypeGating:
    """resolve_otp_value must honor expected_otp_type for the credential-TOTP branch, the same way
    has_otp_source already gates it: a credential TOTP can only ever answer a TOTP expectation."""

    @staticmethod
    def _task() -> SimpleNamespace:
        return SimpleNamespace(
            task_id="tsk_test",
            otp_request_id=None,
            url="https://example.com/login",
            workflow_run_id=None,
            organization_id="o_test",
            totp_verification_url=None,
            totp_identifier="2fa.identifier",
            navigation_payload=None,
        )

    @pytest.mark.asyncio
    async def test_credential_totp_falls_through_to_polling_when_expecting_a_magic_link(self) -> None:
        credential_value = OTPValue(value="424242", type=OTPType.TOTP)
        polled_value = OTPValue(value="https://example.com/magic", type=OTPType.MAGIC_LINK)
        with (
            patch(
                "skyvern.services.otp_service.try_generate_totp_from_credential",
                return_value=credential_value,
            ),
            patch(
                "skyvern.services.otp_service.poll_otp_value",
                new=AsyncMock(return_value=polled_value),
            ) as poll,
        ):
            result = await resolve_otp_value(self._task(), expected_otp_type=OTPType.MAGIC_LINK)

        assert result is polled_value
        poll.assert_awaited_once()
        assert poll.await_args.kwargs["expected_otp_type"] == OTPType.MAGIC_LINK

    @pytest.mark.asyncio
    async def test_credential_totp_still_returned_when_expecting_a_totp(self) -> None:
        credential_value = OTPValue(value="424242", type=OTPType.TOTP)
        with (
            patch(
                "skyvern.services.otp_service.try_generate_totp_from_credential",
                return_value=credential_value,
            ) as credential,
            patch("skyvern.services.otp_service.poll_otp_value", new=AsyncMock()) as poll,
        ):
            result = await resolve_otp_value(self._task(), expected_otp_type=OTPType.TOTP)

        assert result is credential_value
        credential.assert_called_once_with(None, None)
        poll.assert_not_called()


def _mock_org_token() -> MagicMock:
    token = MagicMock()
    token.token = "fake-token"
    return token


def _patch_totp_url_response(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status_code: int,
    headers: dict[str, str],
    response_body: object,
    is_json_response: bool,
) -> None:
    from skyvern.services import otp_service

    async def post_totp_verification_url(*_args: object, **_kwargs: object) -> tuple[int, dict[str, str], object, bool]:
        return status_code, headers, response_body, is_json_response

    monkeypatch.setattr(otp_service, "_post_totp_verification_url", post_totp_verification_url)


@pytest.mark.usefixtures("public_dns")
class TestGetOtpValueFromUrl:
    @pytest.mark.parametrize(
        ("verification_code", "expected"),
        [
            ("123456", OTPValue(value="123456", type="totp")),
            (246813, None),
            ([2, 4, 6, 8, 1, 3], None),
        ],
        ids=["string", "number", "list"],
    )
    @pytest.mark.asyncio
    async def test_returns_totp_from_valid_json_verification_code(
        self, monkeypatch: pytest.MonkeyPatch, verification_code: object, expected: OTPValue | None
    ) -> None:
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"verification_code": verification_code},
            is_json_response=True,
        )

        context = otp_service.WebhookOTPVerificationContext()
        result = await _get_otp_value_from_url(
            organization_id="o_test",
            url="https://example.com/totp",
            api_key="api-key",
            task_id="tsk_test",
            context=context,
        )

        assert result == expected
        assert context.never_conformed() is (expected is None)

    @pytest.mark.asyncio
    async def test_text_plain_200_raises_actionable_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "text/plain; charset=utf-8"},
            response_body="147258",
            is_json_response=False,
        )

        with pytest.raises(FailedToGetTOTPVerificationCode) as exc_info:
            await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                workflow_run_id="wr_test",
            )

        reason = exc_info.value.reason or ""
        assert "https://example.com/totp" not in reason
        assert "totp_webhook_non_json_response" in reason
        assert "http_status=200" in reason
        assert "content_type=text/plain" in reason
        assert "charset" not in reason
        assert "body_preview='[REDACTED_OTP_BODY](length=6,json_like=false)'" in reason
        assert "147258" not in reason
        assert '{"verification_code":"123456"}' in reason
        assert "api-key" not in reason

    @pytest.mark.asyncio
    async def test_text_plain_200_truncates_long_body_preview(self, monkeypatch: pytest.MonkeyPatch) -> None:
        long_body = "x" * 250
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "text/plain"},
            response_body=long_body,
            is_json_response=False,
        )

        with pytest.raises(FailedToGetTOTPVerificationCode) as exc_info:
            await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                workflow_run_id="wr_test",
            )

        reason = exc_info.value.reason or ""
        assert "body_preview='[REDACTED_OTP_BODY](length=250,json_like=false)'" in reason
        assert long_body not in reason

    @pytest.mark.asyncio
    async def test_text_plain_200_reports_absent_content_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={},
            response_body="147258",
            is_json_response=False,
        )

        with pytest.raises(FailedToGetTOTPVerificationCode) as exc_info:
            await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                workflow_run_id="wr_test",
            )

        reason = exc_info.value.reason or ""
        assert "content_type=<absent>" in reason

    @pytest.mark.asyncio
    async def test_text_plain_200_body_preview_uses_single_repr_escaping(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "text/plain"},
            response_body="line1\nline2",
            is_json_response=False,
        )

        with pytest.raises(FailedToGetTOTPVerificationCode) as exc_info:
            await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                workflow_run_id="wr_test",
            )

        reason = exc_info.value.reason or ""
        assert "body_preview='[REDACTED_OTP_BODY](length=11,json_like=false)'" in reason
        assert "line1" not in reason
        assert "line2" not in reason

    @pytest.mark.asyncio
    async def test_json_missing_verification_code_returns_none_and_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import structlog.testing

        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"message": "pending"},
            is_json_response=True,
        )

        with structlog.testing.capture_logs() as logs:
            result = await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                task_id="tsk_test",
            )

        assert result is None
        missing_code_log = next(
            (log for log in logs if "No verification_code found in TOTP webhook response" in log.get("event", "")),
            None,
        )
        assert missing_code_log is not None
        assert "endpoint_url" not in missing_code_log
        assert "https://example.com/totp" not in repr(logs)

    @pytest.mark.asyncio
    async def test_json_non_object_response_returns_none_and_logs_distinct_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import structlog.testing

        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body=["147258"],
            is_json_response=True,
        )

        with structlog.testing.capture_logs() as logs:
            result = await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                task_id="tsk_test",
            )

        assert result is None
        non_object_log = next(
            (log for log in logs if "TOTP webhook response body is not a JSON object" in log.get("event", "")),
            None,
        )
        assert non_object_log is not None
        assert "endpoint_url" not in non_object_log
        assert "https://example.com/totp" not in repr(logs)
        assert not any("No verification_code found in TOTP webhook response" in log.get("event", "") for log in logs)

    @pytest.mark.asyncio
    async def test_non_200_response_returns_none_and_logs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import structlog.testing

        _patch_totp_url_response(
            monkeypatch,
            status_code=500,
            headers={"Content-Type": "text/plain"},
            response_body="temporary outage",
            is_json_response=False,
        )

        with structlog.testing.capture_logs() as logs:
            result = await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                task_id="tsk_test",
            )

        assert result is None
        non_200_log = next(
            (log for log in logs if "TOTP webhook returned non-200 response" in log.get("event", "")), None
        )
        assert non_200_log is not None
        assert "endpoint_url" not in non_200_log
        assert "https://example.com/totp" not in repr(logs)

    @pytest.mark.asyncio
    async def test_relayed_email_in_malformed_json_extracts_code_instead_of_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end: a customer relays a raw OTP email into verification_code,
        producing a body that isn't strict JSON. The login must recover the code
        via the LLM extractor rather than terminating with a contract error."""
        from types import SimpleNamespace

        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        raw_email = (
            "Verification Code - Your One-Time Passcode for Secure Account Login\r\n"
            "WARNING! EXTERNAL EMAIL.\r\nYour passcode is 654321."
        )
        body = '{\r\n  "task_id": "tsk_test",\r\n  "verification_code": "' + raw_email + '"\r\n}'
        seam = AsyncMock(return_value=TOTPVerificationResponse(status_code=200, body=body, headers={}))
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        async def fake_parse_otp_login(
            content: str, organization_id: str, *_args: object, **_kwargs: object
        ) -> OTPValue:
            assert "654321" in content
            return OTPValue(value="654321", type="totp")

        monkeypatch.setattr(otp_service, "parse_otp_login", fake_parse_otp_login)

        result = await _get_otp_value_from_url(
            organization_id="o_test",
            url="https://example.com/totp",
            api_key="api-key",
            task_id="tsk_test",
        )

        assert result == OTPValue(value="654321", type="totp")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("expected_otp_type", "resolved"),
        [
            pytest.param(OTPType.TOTP, OTPValue(value="654321", type="totp"), id="code_poll_gets_the_code"),
            pytest.param(
                OTPType.MAGIC_LINK,
                OTPValue(value="https://example.com/signin?token=abc", type="magic_link"),
                id="link_poll_gets_the_link",
            ),
        ],
    )
    async def test_webhook_parse_enforces_the_expected_otp_type(
        self, monkeypatch: pytest.MonkeyPatch, expected_otp_type: OTPType, resolved: OTPValue
    ) -> None:
        """A relayed email carrying both a code and a sign-in link resolved to whichever the
        unenforced parse happened to pick, so a code-entry login could be handed the link. The
        expected type must reach the parser, as it already does on the stored-code path."""
        from skyvern.services import otp_service

        raw_email = "Your passcode is 654321. Or sign in directly: https://example.com/signin?token=abc"
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"verification_code": raw_email},
            is_json_response=True,
        )

        async def fake_parse_otp_login(
            content: str, organization_id: str, enforced_otp_type: OTPType | None = None
        ) -> OTPValue | None:
            assert enforced_otp_type is expected_otp_type
            if enforced_otp_type is OTPType.MAGIC_LINK:
                return OTPValue(value="https://example.com/signin?token=abc", type="magic_link")
            return OTPValue(value="654321", type="totp")

        monkeypatch.setattr(otp_service, "parse_otp_login", fake_parse_otp_login)

        result = await _get_otp_value_from_url(
            organization_id="o_test",
            url="https://example.com/totp",
            api_key="api-key",
            task_id="tsk_test",
            expected_otp_type=expected_otp_type,
        )

        assert result == resolved

    @pytest.mark.asyncio
    async def test_webhook_otp_of_another_type_keeps_polling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A parse that answers with the other OTP type despite the enforcement must not be handed
        back as the caller's answer: the code may still arrive within the polling budget."""
        from skyvern.services import otp_service

        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"verification_code": "Sign in here: https://example.com/signin?token=abc"},
            is_json_response=True,
        )
        monkeypatch.setattr(
            otp_service,
            "parse_otp_login",
            AsyncMock(return_value=OTPValue(value="https://example.com/signin?token=abc", type="magic_link")),
        )

        result = await _get_otp_value_from_url(
            organization_id="o_test",
            url="https://example.com/totp",
            api_key="api-key",
            task_id="tsk_test",
            expected_otp_type=OTPType.TOTP,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_parse_failure_warning_omits_raw_content_keeps_length(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        raw_content = "this-is-a-relayed-email-with-code-135790-inside"
        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"verification_code": raw_content},
            is_json_response=True,
        )

        async def fake_parse_otp_login(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(otp_service, "parse_otp_login", fake_parse_otp_login)

        with structlog.testing.capture_logs() as logs:
            result = await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="api-key",
                task_id="tsk_test",
            )

        assert result is None

        warning = next((r for r in logs if r.get("event") == "Failed to parse otp login from the totp url"), None)
        assert warning is not None
        assert "content_preview" not in warning
        assert warning["content_length"] == len(raw_content)
        for record in logs:
            assert raw_content not in repr(record)
            for value in record.values():
                assert raw_content not in str(value)

    @pytest.mark.asyncio
    async def test_insufficient_credit_skip_does_not_log_webhook_parse_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from skyvern.services import otp_service

        _patch_totp_url_response(
            monkeypatch,
            status_code=200,
            headers={"Content-Type": "application/json"},
            response_body={"verification_code": "Long relayed authentication message."},
            is_json_response=True,
        )
        monkeypatch.setattr(
            otp_service,
            "parse_otp_login",
            AsyncMock(side_effect=otp_service.InsufficientCreditsForOTPParse),
        )

        with structlog.testing.capture_logs() as logs:
            result = await _get_otp_value_from_url(
                organization_id="o_test",
                url="https://example.com/totp",
                api_key="",
                task_id="tsk_test",
            )

        assert result is None
        assert all(record.get("event") != "Failed to parse OTP content by LLM call" for record in logs)
        assert all(record.get("event") != "Failed to parse otp login from the totp url" for record in logs)


class TestCleanUrl:
    """Every HTML spelling of "&" must decode; nothing else may be touched."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://e.test/v?a=1&amp;token=abc", "https://e.test/v?a=1&token=abc"),
            ("https://e.test/v?a=1&AMP;token=abc", "https://e.test/v?a=1&token=abc"),
            ("https://e.test/v?a=1&#38;token=abc", "https://e.test/v?a=1&token=abc"),
            ("https://e.test/v?a=1&#038;token=abc", "https://e.test/v?a=1&token=abc"),
            ("https://e.test/v?a=1&#x26;token=abc", "https://e.test/v?a=1&token=abc"),
            ("https://e.test/v?a=1&#X26;token=abc", "https://e.test/v?a=1&token=abc"),
            # Legacy entity names used as ordinary query parameters must survive byte-exact.
            ("https://e.test/v?token=abc&copy=1", "https://e.test/v?token=abc&copy=1"),
            ("https://e.test/v?token=abc&amp=1", "https://e.test/v?token=abc&amp=1"),
            ("https://e.test/v?token=abc&times=2", "https://e.test/v?token=abc&times=2"),
            ("https://e.test/v?token=abc.", "https://e.test/v?token=abc"),
        ],
    )
    def test_decodes_only_ampersands(self, raw: str, expected: str) -> None:
        assert _clean_url(raw) == expected


def _patch_otp_llm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    otp_type: str,
    otp_value: str | None,
) -> AsyncMock:
    """Patch the prompt/LLM/billing seams of parse_otp_login and return the LLM handler mock."""
    handler = AsyncMock(
        return_value={
            "reasoning": "r",
            "otp_type": otp_type,
            "otp_value_found": otp_value is not None,
            "otp_value": otp_value,
        }
    )
    monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
    monkeypatch.setattr(
        otp_service.app,
        "AGENT_FUNCTION",
        SimpleNamespace(
            has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
            charge_for_otp_parse=AsyncMock(),
        ),
        raising=False,
    )
    return handler


class TestParseOtpLogin:
    @pytest.mark.asyncio
    async def test_parser_log_omits_raw_code_and_reasoning_keeps_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from skyvern.services import otp_service

        raw = "135790"
        answers = iter(
            [
                {"otp_value_found": False, "reasoning": f"The code is {raw}, but I can’t disclose sign-in codes."},
                {"otp_value_found": True, "otp_number": 1, "reasoning": f"the link, not {raw}"},
                {"otp_value_found": True, "otp_number": 4, "reasoning": f"the code is {raw}"},
            ]
        )

        async def fake_handler(*, prompt: str, **_kwargs: object) -> dict[str, object]:
            assert "<<1>>https://example.test/help or enter <<2>>" in prompt
            assert f"<<2>>1234Code{raw}This (digits only: <<3>>1234, <<4>>{raw}) code" in prompt
            return {"otp_type": "totp", **next(answers)}

        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", fake_handler, raising=False)

        with structlog.testing.capture_logs() as logs:
            results = [
                await parse_otp_login(
                    content=f"See https://example.test/help or enter 1234Code{raw}This code expires. Reference: {raw}77",
                    organization_id="o_test",
                    enforced_otp_type=OTPType.TOTP,
                    reading=reading,
                )
                for reading in (1, 2, 3)
            ]

        assert results == [None, None, OTPValue(value=raw, type="totp")]

        for record in logs:
            assert raw not in repr(record)
            for value in record.values():
                assert raw not in str(value)

        readings = [r for r in logs if r.get("event") == "OTP Login Parser Response"]
        assert [(r["otp_value_found"], r["miss_reason"]) for r in readings] == [
            (False, "declined"),
            (True, "position wrong"),
            (True, None),
        ]
        parser = readings[-1]
        assert "resp" not in parser
        assert "reasoning" not in parser
        assert "otp_value" not in parser
        assert parser["otp_type"] == "totp"
        assert parser["otp_length"] == len(raw)

    @pytest.mark.asyncio
    async def test_off_schema_response_returns_none_without_leaking_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from skyvern.services import otp_service

        raw_content = "Long email body requesting OTP 424242 to finish sign in."
        off_schema_resp = {"otp_type": "totp", "otp_value": "424242"}

        async def fake_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            return off_schema_resp

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", fake_handler, raising=False)

        with structlog.testing.capture_logs() as logs:
            result = await parse_otp_login(content=raw_content, organization_id="o_test")

        assert result is None

        warning = next((r for r in logs if r.get("exception_type") == "ValidationError"), None)
        assert warning is not None
        assert warning["organization_id"] == "o_test"
        assert "content" not in warning
        assert "resp" not in warning
        for record in logs:
            assert raw_content not in repr(record)
            assert "424242" not in repr(record)
            for value in record.values():
                assert raw_content not in str(value)
                assert "424242" not in str(value)

    @pytest.mark.asyncio
    async def test_charges_for_parse_even_when_no_code_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        async def no_code_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"reasoning": "no code present", "otp_type": None, "otp_value_found": False, "otp_value": None}

        charge = AsyncMock()
        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", no_code_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=charge,
            ),
            raising=False,
        )

        for reading in (1, 2):
            result = await parse_otp_login(
                content="raw email body with no code inside it", organization_id="o_test", reading=reading
            )
            assert result is None

        charge.assert_awaited_once_with("o_test")

    @pytest.mark.asyncio
    async def test_bare_magic_link_url_stored_verbatim_without_llm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        # A ~1000-char Clerk magic link; the LLM must never see it (re-typing corrupts one char -> bad sig).
        magic_link = "https://clerk.skyvern.com/v1/verify?token=" + "a1B2c3D4" * 120
        llm_handler = AsyncMock()
        charge = AsyncMock()
        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", llm_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=charge,
            ),
            raising=False,
        )

        result = await parse_otp_login(content=f"  {magic_link}  ", organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # byte-exact, trimmed
        assert result.type == OTPType.MAGIC_LINK
        llm_handler.assert_not_awaited()  # LLM skipped entirely
        charge.assert_awaited_once_with("o_test")  # still a billable parse — bill unchanged

    @pytest.mark.asyncio
    async def test_corrupted_llm_magic_link_recovered_verbatim_from_content(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from skyvern.services import otp_service

        magic_link = "https://clerk.skyvern.com/v1/verify?token=" + "Zm9vYmFy" * 100
        content = f"Hi there, click to sign in:\n{magic_link}\nThanks!"  # blob -> LLM path, not the fast path
        corrupted = magic_link.replace("skyvern", "skyverm")  # the classic rn->m corruption

        async def corrupting_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {
                "reasoning": "found link",
                "otp_type": "magic_link",
                "otp_value_found": True,
                "otp_value": corrupted,
            }

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", corrupting_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # corrupted LLM value rejected; verbatim recovered from content
        assert corrupted not in result.value

    @pytest.mark.asyncio
    async def test_plain_code_email_still_parses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        content = "Your verification code is 428913. It expires in 10 minutes."

        async def code_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"reasoning": "found code", "otp_type": "totp", "otp_value_found": True, "otp_value": "428913"}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", code_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == "428913"
        assert result.type == OTPType.TOTP

    @pytest.mark.asyncio
    async def test_recovers_the_located_url_among_decoys_and_html(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        magic_link = "https://clerk.skyvern.com/v1/verify?token=" + "Zm9vYmFy" * 100
        content = (  # tracking/logo + unsubscribe decoys, real link inside an href="...">Sign anchor
            "https://track.example.com/o.png?id=987654\n"
            f'<a href="{magic_link}">Sign in</a>\n'
            "https://example.com/unsubscribe?u=42"
        )
        corrupted = magic_link.replace("skyvern", "skyverm")  # one-char corruption of the located link

        async def handler(*_a: object, **_k: object) -> dict[str, object]:
            return {"reasoning": "r", "otp_type": "magic_link", "otp_value_found": True, "otp_value": corrupted}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # the located link, not the logo/unsubscribe decoys
        assert '">Sign' not in result.value  # href boundary respected — no trailing markup

    @pytest.mark.asyncio
    async def test_recovers_complete_url_when_llm_truncates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        magic_link = "https://clerk.skyvern.com/v1/verify?token=" + "Zm9vYmFy" * 100
        content = f"Sign in: {magic_link}"
        truncated = magic_link[:600]  # an exact prefix — a substring of content, but incomplete

        async def handler(*_a: object, **_k: object) -> dict[str, object]:
            return {"reasoning": "r", "otp_type": "magic_link", "otp_value_found": True, "otp_value": truncated}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # complete URL, not the truncated prefix the LLM returned

    @pytest.mark.asyncio
    async def test_spaced_numeric_code_returned_without_separators(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        content = "Your code is 123 456 - enter it to continue."

        async def handler(*_a: object, **_k: object) -> dict[str, object]:
            return {"reasoning": "r", "otp_type": "totp", "otp_value_found": True, "otp_value": "123456"}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == "123456"  # separators stripped — the digits the site expects

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "llm_value", "expected"),
        [
            ("code is\t1234\t5678", "12345678", "12345678"),
            ("code is 12-3456", "123456", "123456"),
            ("Your code is 1234 567", "1234567", "1234567"),
        ],
    )
    async def test_verbatim_numeric_code_keeps_permissive_grouping(
        self,
        monkeypatch: pytest.MonkeyPatch,
        content: str,
        llm_value: str,
        expected: str,
    ) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value=llm_value)

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == expected

    @pytest.mark.asyncio
    async def test_hyphenated_code_is_not_welded_to_following_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123456")

        result = await parse_otp_login(content="Your code is 123-456 789", organization_id="o_test")

        assert result is not None
        assert result.value == "123456"

    @pytest.mark.asyncio
    async def test_recovers_url_stripping_trailing_sentence_punctuation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        magic_link = "https://clerk.skyvern.com/v1/verify?token=" + "Zm9vYmFy" * 100
        content = f"Please click {magic_link}."  # trailing period is prose, not part of the URL
        corrupted = magic_link.replace("skyvern", "skyverm")

        async def handler(*_a: object, **_k: object) -> dict[str, object]:
            return {"reasoning": "r", "otp_type": "magic_link", "otp_value_found": True, "otp_value": corrupted}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # trailing period stripped
        assert not result.value.endswith(".")

    @pytest.mark.asyncio
    async def test_recovers_url_decoding_html_entities(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        decoded = "https://clerk.skyvern.com/v1/verify?token=" + "Zm9vYmFy" * 100 + "&redirect=/home"
        encoded_in_body = decoded.replace("&", "&amp;")
        content = f'<a href="{encoded_in_body}">Sign in</a>'  # raw HTML email body
        corrupted = decoded.replace("skyvern", "skyverm")

        async def handler(*_a: object, **_k: object) -> dict[str, object]:
            return {"reasoning": "r", "otp_type": "magic_link", "otp_value_found": True, "otp_value": corrupted}

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=AsyncMock(),
            ),
            raising=False,
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == decoded  # &amp; decoded to &, href boundary respected
        assert "&amp;" not in result.value

    @pytest.mark.asyncio
    async def test_bare_url_fast_path_strips_trailing_sentence_punctuation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        magic_link = "https://example.test/verify?token=abc"
        handler = _patch_otp_llm(monkeypatch, otp_type="magic_link", otp_value=None)

        result = await parse_otp_login(content=f"{magic_link}.", organization_id="o_test")

        assert result == OTPValue(value=magic_link, type=OTPType.MAGIC_LINK)  # period dropped, link still signs
        handler.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bare_url_fast_path_keeps_legacy_entity_query_parameter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        magic_link = "https://example.test/verify?token=abc&copy=1"  # "&copy" is also a legacy HTML entity
        _patch_otp_llm(monkeypatch, otp_type="magic_link", otp_value=None)

        result = await parse_otp_login(content=magic_link, organization_id="o_test")

        assert result == OTPValue(value=magic_link, type=OTPType.MAGIC_LINK)  # not "...abc©=1"

    @pytest.mark.asyncio
    async def test_bare_url_fast_path_accepts_uppercase_scheme(self, monkeypatch: pytest.MonkeyPatch) -> None:
        magic_link = "HTTPS://example.test/verify?token=abc"
        handler = _patch_otp_llm(monkeypatch, otp_type="magic_link", otp_value=None)

        result = await parse_otp_login(content=magic_link, organization_id="o_test")

        assert result == OTPValue(value=magic_link, type=OTPType.MAGIC_LINK)
        handler.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_uppercase_scheme_url_in_text_recovered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        magic_link = "HTTPS://example.test/verify?token=abc123"
        _patch_otp_llm(monkeypatch, otp_type="magic_link", otp_value=magic_link)

        result = await parse_otp_login(content=f"Sign in here: {magic_link} and welcome.", organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # candidate extraction is scheme-case-insensitive

    @pytest.mark.asyncio
    async def test_truncated_numeric_code_recovers_complete_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="12345")

        result = await parse_otp_login(content="Your verification code is 123456.", organization_id="o_test")

        assert result is not None
        assert result.value == "123456"  # the complete run, not the LLM's truncation

    @pytest.mark.asyncio
    async def test_truncation_ending_at_a_display_separator_recovers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123")

        result = await parse_otp_login(content="Your code is 123-456", organization_id="o_test")

        assert result is not None
        assert result.value == "123456"  # a separator is not a token boundary for a code

    @pytest.mark.asyncio
    async def test_truncation_ending_at_a_space_separator_recovers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123")

        result = await parse_otp_login(content="Your code is 123 456 to continue.", organization_id="o_test")

        assert result is not None
        assert result.value == "123456"

    @pytest.mark.asyncio
    async def test_ambiguous_truncation_returns_nothing_rather_than_a_decoy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123")

        result = await parse_otp_login(content="Order 1234. Your code is 123-456", organization_id="o_test")

        assert result is None  # "1234" scores higher than "123456"; serving an order number would be worse

    @pytest.mark.asyncio
    async def test_adjacent_numeric_field_is_not_welded_onto_the_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123456")

        result = await parse_otp_login(content="Use code 123456 10 minutes remaining", organization_id="o_test")

        assert result is not None
        assert result.value == "123456"  # not "12345610", a value that appears nowhere in the source

    @pytest.mark.asyncio
    async def test_tied_approximate_matches_return_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="123458")

        result = await parse_otp_login(content="Codes 123456 and 123457 were issued", organization_id="o_test")

        assert result is None  # both score 0.833; picking either would be a guess

    @pytest.mark.asyncio
    async def test_code_repeated_in_the_message_is_one_candidate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="12345")

        result = await parse_otp_login(
            content="Your code is 123456. Reminder: code 123456 expires soon.", organization_id="o_test"
        )

        assert result is not None
        assert result.value == "123456"  # duplicates are not competing candidates

    @pytest.mark.asyncio
    async def test_bare_url_with_trailing_markup_is_not_fast_pathed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        magic_link = "https://example.test/verify?token=abc"
        handler = _patch_otp_llm(monkeypatch, otp_type="magic_link", otp_value=magic_link)

        result = await parse_otp_login(content=f"{magic_link}<br>", organization_id="o_test")

        assert result is not None
        assert result.value == magic_link  # markup excluded, not stored as part of the link
        handler.assert_awaited()  # markup means it is not a bare URL, so the LLM path runs

    @pytest.mark.asyncio
    async def test_alphanumeric_truncation_at_separator_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="AB")

        result = await parse_otp_login(content="Your code is AB-12", organization_id="o_test")

        assert result is None

    @pytest.mark.asyncio
    async def test_alphanumeric_code_accepted_when_complete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="AB12CD")

        result = await parse_otp_login(content="Your code is AB12CD - it expires soon.", organization_id="o_test")

        assert result is not None
        assert result.value == "AB12CD"

    @pytest.mark.asyncio
    async def test_truncated_alphanumeric_code_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value="AB12C")

        result = await parse_otp_login(content="Your code is AB12CD - it expires soon.", organization_id="o_test")

        assert result is None  # no digit-run candidate to recover from; better than storing a short code

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "next_word"),
        [("482913", "This"), ("202613", "Note"), ("551207", "Enter")],
    )
    async def test_code_glued_to_the_next_word_is_recovered_not_the_footer_year(
        self, monkeypatch: pytest.MonkeyPatch, code: str, next_word: str
    ) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value=code)
        content = (
            f"Your verification code is {code}{next_word} code expires in 10 minutes. "
            "(c)2026 Example Co, 1 Example Way, Exampletown 99999"
        )

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == code

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "llm_value", "expected"),
        [
            (
                (
                    "Your verification code is 482913This code expires in 10 minutes. "
                    "(c)2026 Example Co, 1 Example Way, Exampletown 99999"
                ),
                "48291",
                "482913",
            ),
            ("Your verification code is 202613This code expires in 10 minutes. (c)2026Example Co", "2026", "202613"),
            ("Your verification code is 482913. Order 48291377Shipped today. (c)2026Example Co", "48291", "482913"),
        ],
        ids=["glued_code", "glued_code_read_as_glued_year", "separate_code_beside_glued_number"],
    )
    async def test_truncated_read_recovers_the_whole_code_not_a_glued_number(
        self, monkeypatch: pytest.MonkeyPatch, content: str, llm_value: str, expected: str
    ) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value=llm_value)

        result = await parse_otp_login(content=content, organization_id="o_test")

        assert result is not None
        assert result.value == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("llm_value", ["482913ab56", "48291356"], ids=["case_misread", "letters_dropped"])
    async def test_case_misread_or_letter_dropped_alphanumeric_code_is_not_cut_to_its_digits(
        self, monkeypatch: pytest.MonkeyPatch, llm_value: str
    ) -> None:
        _patch_otp_llm(monkeypatch, otp_type="totp", otp_value=llm_value)

        result = await parse_otp_login(content="Your code: 482913Ab56 (c)2026 Example Co", organization_id="o_test")

        assert result is None or result.value == "482913Ab56"  # never the fragment "482913" or the year

    @pytest.mark.asyncio
    async def test_does_not_charge_when_llm_call_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
        from skyvern.services import otp_service

        async def failing_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise LLMProviderError("gemini-3-flash-preview")

        charge = AsyncMock()
        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", failing_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=True),
                charge_for_otp_parse=charge,
            ),
            raising=False,
        )

        with pytest.raises(LLMProviderError):
            await parse_otp_login(content="raw email body that exceeds ten chars", organization_id="o_test")

        charge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_llm_and_charge_when_out_of_credits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        raw_content = "Long relayed message without a verification code."
        llm_handler = AsyncMock()
        charge = AsyncMock()
        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", llm_handler, raising=False)
        monkeypatch.setattr(
            otp_service.app,
            "AGENT_FUNCTION",
            SimpleNamespace(
                has_sufficient_credit_for_otp_parse=AsyncMock(return_value=False),
                charge_for_otp_parse=charge,
            ),
            raising=False,
        )

        with structlog.testing.capture_logs() as logs:
            with pytest.raises(otp_service.InsufficientCreditsForOTPParse):
                await parse_otp_login(content=raw_content, organization_id="o_test")

        assert any(
            record.get("event") == "Skipping OTP parse; organization has insufficient credits" for record in logs
        )
        assert all(raw_content not in repr(record) for record in logs)
        llm_handler.assert_not_awaited()
        charge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_backend_provider_error_propagates_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
        from skyvern.services import otp_service

        async def failing_handler(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise LLMProviderError("gemini-3-flash-preview")

        monkeypatch.setattr(otp_service.prompt_engine, "load_prompt", lambda *a, **k: "prompt")
        monkeypatch.setattr(otp_service.app, "SECONDARY_LLM_API_HANDLER", failing_handler, raising=False)

        with pytest.raises(LLMProviderError):
            await parse_otp_login(content="raw email body that exceeds ten chars", organization_id="o_test")


class TestPollOtpValueRetry:
    """poll_otp_value retries fetch failures across the full wall-clock timeout window."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url_result,email_result,expected_source",
        [
            ("code", None, "verification_url"),
            (None, "code", "connected_email"),
            (None, None, "stored_code"),
            ("rejected", "code", "connected_email"),
            ("rejected", "rejected", "stored_code"),
        ],
    )
    async def test_success_source_names_the_accepted_path_after_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        url_result: str | None,
        email_result: str | None,
        expected_source: str,
    ) -> None:
        code = OTPValue(value="246810", type=OTPType.TOTP)
        rejected = OTPValue(value="135790", type=OTPType.TOTP)
        values = {"code": code, "rejected": rejected, None: None}
        config_before = structlog.get_config()
        capture_factory = structlog.testing.CapturingLoggerFactory()
        monkeypatch.setattr(
            otp_service,
            "LOG",
            structlog.wrap_logger(
                capture_factory(),
                processors=[add_log_context, escape_reserved_log_keys, structlog.processors.JSONRenderer()],
                cache_logger_on_first_use=False,
            ),
        )
        monkeypatch.setattr(otp_service, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_url", AsyncMock(return_value=values[url_result]))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_email", AsyncMock(return_value=values[email_result]))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_db", AsyncMock(return_value=code))
        monkeypatch.setattr(otp_service.app.AGENT_FUNCTION, "enforce_totp_identifier_credential_use", AsyncMock())
        monkeypatch.setattr(
            otp_service.app.DATABASE.organizations,
            "get_webhook_signing_api_key",
            AsyncMock(return_value=_mock_org_token()),
        )
        result = await poll_otp_value(
            organization_id="o_test",
            totp_identifier="otp@example.test",
            totp_verification_url="https://example.test/poll?token=synthetic-secret",
            rejected_code_hash=hashlib.sha256(rejected.value.encode()).hexdigest(),
        )

        assert result == code
        assert structlog.get_config() == config_before
        logs = [json.loads(call.args[0]) for call in capture_factory.logger.calls]
        (success,) = (record for record in logs if record["event"] == "Got otp value")
        assert success["otp_poll_source"] == expected_source
        assert "source" not in success
        assert "event_source" not in success
        for secret in (code.value, rejected.value, "otp@example.test", "synthetic-secret", "fake-token"):
            assert secret not in repr(logs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "has_url,has_identifier,expires_before_poll,expected_source",
        [
            (True, False, False, "verification_url"),
            (False, True, False, "stored_code"),
            (True, True, False, "stored_code"),
            (True, True, True, "not_polled"),
            (False, False, False, "not_polled"),
        ],
    )
    async def test_timeout_source_names_the_last_attempted_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        has_url: bool,
        has_identifier: bool,
        expires_before_poll: bool,
        expected_source: str,
    ) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc).replace(tzinfo=None)
        ticks = iter([base, base + timedelta(seconds=1), base + timedelta(minutes=16), base + timedelta(minutes=16)])
        monkeypatch.setattr(otp_service, "datetime", SimpleNamespace(utcnow=lambda: next(ticks)))
        monkeypatch.setattr(otp_service, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_url", AsyncMock(return_value=None))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_email", AsyncMock(return_value=None))
        monkeypatch.setattr(otp_service, "_get_otp_value_from_db", AsyncMock(return_value=None))
        monkeypatch.setattr(otp_service.app.AGENT_FUNCTION, "enforce_totp_identifier_credential_use", AsyncMock())
        monkeypatch.setattr(
            otp_service.app.DATABASE.organizations,
            "get_webhook_signing_api_key",
            AsyncMock(return_value=_mock_org_token()),
        )

        with structlog.testing.capture_logs() as logs, pytest.raises(NoTOTPVerificationCodeFound):
            await poll_otp_value(
                organization_id="o_test",
                totp_identifier="otp@example.test" if has_identifier else None,
                totp_verification_url="https://example.test/poll" if has_url else None,
                max_wait_seconds=0.0 if expires_before_poll else None,
            )

        (timeout,) = (record for record in logs if record["event"] == "Polling otp value timed out")
        assert timeout["otp_poll_source"] == expected_source
        assert "otp@example.test" not in repr(logs)
        assert "https://example.test/poll" not in repr(logs)

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    async def test_max_wait_shortens_the_window_and_raises_the_timeout_itself(
        self, mock_settings: MagicMock, mock_app: MagicMock, mock_fetch: AsyncMock, mock_sleep: AsyncMock
    ) -> None:
        # A caller polling in bounded slices gets the regular NoTOTPVerificationCodeFound at its own
        # cap instead of cancelling the poll mid-request.
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        mock_fetch.return_value = None

        with pytest.raises(NoTOTPVerificationCodeFound):
            await poll_otp_value(
                organization_id="o_test",
                task_id="tsk_test",
                totp_verification_url="https://example.com/mfa",
                max_wait_seconds=0.0,
            )
        assert mock_fetch.await_count == 0

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_db", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_email", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.settings")
    async def test_poll_started_at_anchors_the_email_search_but_not_the_db_search(
        self,
        mock_settings: MagicMock,
        mock_email: AsyncMock,
        mock_db: AsyncMock,
        mock_sleep: AsyncMock,
    ) -> None:
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_email.return_value = None
        otp = OTPValue(value="123456")
        mock_db.return_value = otp
        first_slice_started = datetime.utcnow() - timedelta(minutes=3)

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            totp_identifier="otp@example.test",
            max_wait_seconds=120.0,
            poll_started_at=first_slice_started,
        )

        assert result == otp
        assert mock_email.await_args is not None and mock_db.await_args is not None
        assert mock_email.await_args.kwargs["created_after"] == first_slice_started
        assert mock_db.await_args.kwargs["created_after"] is None

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    async def test_passes_workflow_permanent_id_to_totp_url_fetch(
        self, mock_settings: MagicMock, mock_app: MagicMock, mock_fetch: AsyncMock, mock_sleep: AsyncMock
    ) -> None:
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        otp = OTPValue(value="123456")
        mock_fetch.return_value = otp

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            workflow_permanent_id="wpid_test",
            totp_verification_url="https://example.com/mfa",
        )

        assert result == otp
        assert mock_fetch.await_count == 1
        args, kwargs = mock_fetch.await_args
        assert args == ("o_test", "https://example.com/mfa", "fake-token")
        assert kwargs["task_id"] == "tsk_test"
        assert kwargs["workflow_run_id"] == "wr_test"
        assert kwargs["workflow_permanent_id"] == "wpid_test"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("otp_request_id", [None, "otpr_test"])
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_db", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_email", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.settings")
    async def test_falls_back_to_db_when_email_has_no_code(
        self,
        mock_settings: MagicMock,
        mock_email: AsyncMock,
        mock_db: AsyncMock,
        mock_sleep: AsyncMock,
        otp_request_id: str | None,
    ) -> None:
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_email.return_value = None
        otp = OTPValue(value="https://auth.example.test/magic", type=OTPType.MAGIC_LINK)
        mock_db.return_value = otp

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            workflow_id="w_test",
            workflow_run_id="wr_test",
            workflow_permanent_id="wpid_test",
            otp_request_id=otp_request_id,
            totp_identifier="otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
        )

        assert result == otp
        if otp_request_id is None:
            mock_email.assert_awaited_once()
        else:
            mock_email.assert_not_awaited()
        mock_db.assert_awaited_once()
        assert mock_db.await_args is not None
        assert mock_db.await_args.kwargs["otp_request_id"] == otp_request_id
        assert mock_db.await_args.kwargs["workflow_id"] == "w_test"
        if otp_request_id is None:
            assert mock_email.await_args is not None
            assert mock_email.await_args.kwargs["workflow_id"] == "w_test"
            assert mock_email.await_args.kwargs["expected_otp_type"] == OTPType.MAGIC_LINK

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_db", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_email", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    @pytest.mark.parametrize("otp_request_id", [None, "otpr_test"])
    async def test_prefers_url_before_email_and_db_when_url_has_code(
        self,
        mock_settings: MagicMock,
        mock_app: MagicMock,
        mock_email: AsyncMock,
        mock_url: AsyncMock,
        mock_db: AsyncMock,
        mock_sleep: AsyncMock,
        otp_request_id: str | None,
    ) -> None:
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.AGENT_FUNCTION.enforce_totp_identifier_credential_use = AsyncMock()
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        claimed_webhooks: list[dict[str, object]] = []

        async def claim_strict_webhook_otp_code(**kwargs: object) -> bool:
            claimed_webhooks.append(kwargs)
            return True

        mock_app.DATABASE.otp.claim_strict_webhook_otp_code = claim_strict_webhook_otp_code
        otp = OTPValue(value="123456", type=OTPType.TOTP)
        mock_url.return_value = otp
        mock_email.return_value = OTPValue(value="654321", type=OTPType.TOTP)

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            workflow_permanent_id="wpid_test",
            otp_request_id=otp_request_id,
            totp_identifier="otp@example.com",
            totp_verification_url="https://example.com/mfa",
        )

        assert result == otp
        mock_url.assert_awaited_once()
        mock_email.assert_not_awaited()
        mock_db.assert_not_awaited()
        assert claimed_webhooks == (
            []
            if otp_request_id is None
            else [
                {
                    "organization_id": "o_test",
                    "otp_request_id": "otpr_test",
                    "content": "123456",
                    "code": "123456",
                    "otp_type": OTPType.TOTP,
                    "task_id": "tsk_test",
                    "workflow_run_id": "wr_test",
                }
            ]
        )

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_db", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_email", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    async def test_falls_back_to_email_before_db_when_url_has_no_code(
        self,
        mock_settings: MagicMock,
        mock_app: MagicMock,
        mock_email: AsyncMock,
        mock_url: AsyncMock,
        mock_db: AsyncMock,
        mock_sleep: AsyncMock,
    ) -> None:
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.AGENT_FUNCTION.enforce_totp_identifier_credential_use = AsyncMock()
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        mock_url.return_value = None
        otp = OTPValue(value="123456", type=OTPType.TOTP)
        mock_email.return_value = otp

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            workflow_permanent_id="wpid_test",
            totp_identifier="otp@example.com",
            totp_verification_url="https://example.com/mfa",
        )

        assert result == otp
        mock_url.assert_awaited_once()
        mock_email.assert_awaited_once()
        mock_db.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_db", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_email", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    @patch("skyvern.services.otp_service.datetime")
    async def test_falls_back_to_db_after_url_and_email_preserves_db_cutoff_default(
        self,
        mock_datetime: MagicMock,
        mock_settings: MagicMock,
        mock_app: MagicMock,
        mock_email: AsyncMock,
        mock_url: AsyncMock,
        mock_db: AsyncMock,
        mock_sleep: AsyncMock,
    ) -> None:
        start = datetime(2026, 1, 1, 12, 0, 0)
        mock_datetime.utcnow.return_value = start
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.AGENT_FUNCTION.enforce_totp_identifier_credential_use = AsyncMock()
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        mock_url.return_value = None
        mock_email.return_value = None
        otp = OTPValue(value="123456", type=OTPType.TOTP)
        mock_db.return_value = otp

        result = await poll_otp_value(
            organization_id="o_test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            workflow_permanent_id="wpid_test",
            totp_identifier="otp@example.com",
            totp_verification_url="https://example.com/mfa",
        )

        assert result == otp
        mock_url.assert_awaited_once()
        mock_email.assert_awaited_once()
        mock_db.assert_awaited_once()
        assert mock_email.await_args.kwargs["created_after"] == start
        assert mock_db.await_args.kwargs["created_after"] is None

    @pytest.mark.asyncio
    async def test_does_not_short_circuit_during_extended_outage(self) -> None:
        """Persistent webhook errors must not exit polling before the wall-clock timeout fires (SKY-9553)."""
        base = datetime(2026, 1, 1, 12, 0, 0)
        utcnow_returns = [base] + [base + timedelta(seconds=60 * (i + 1)) for i in range(8)]

        with (
            patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock),
            patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock) as mock_fetch,
            patch("skyvern.services.otp_service.app") as mock_app,
            patch("skyvern.services.otp_service.settings") as mock_settings,
            patch("skyvern.services.otp_service.datetime") as mock_datetime,
        ):
            mock_datetime.utcnow.side_effect = utcnow_returns
            mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
            mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())

            otp = OTPValue(value="424242")
            mock_fetch.side_effect = [
                *([FailedToGetTOTPVerificationCode(reason="connection refused")] * 7),
                otp,
            ]

            result = await poll_otp_value(
                organization_id="o_test",
                task_id="tsk_test",
                totp_verification_url="https://example.com/mfa",
            )
            assert result == otp
            assert mock_fetch.call_count == 8

    @pytest.mark.asyncio
    async def test_raises_failed_with_reason_when_timeout_during_failure_streak(self) -> None:
        """When timeout fires while webhook still fails, surface only sanitized failure context."""
        base = datetime(2026, 1, 1, 12, 0, 0)
        utcnow_returns = [
            base,  # start_datetime
            base + timedelta(seconds=30),  # iter 1: not timed out, fetch fails
            base + timedelta(seconds=60),  # iter 2: not timed out, fetch fails
            base + timedelta(minutes=16),  # iter 3: at the deadline, fetch fails
            base + timedelta(minutes=16),  # iter 4: timed out
        ]

        with (
            patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock),
            patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock) as mock_fetch,
            patch("skyvern.services.otp_service.app") as mock_app,
            patch("skyvern.services.otp_service.settings") as mock_settings,
            patch("skyvern.services.otp_service.datetime") as mock_datetime,
        ):
            mock_datetime.utcnow.side_effect = utcnow_returns
            mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
            mock_app.AGENT_FUNCTION.enforce_totp_identifier_credential_use = AsyncMock()
            mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
            raw_identifier = "otp@example.com"
            raw_url = "https://example.com/mfa?token=secret"
            raw_code = "135790"
            mock_fetch.side_effect = FailedToGetTOTPVerificationCode(
                reason=f"connection refused for {raw_identifier} at {raw_url} after code {raw_code}"
            )

            with structlog.testing.capture_logs() as logs:
                with pytest.raises(FailedToGetTOTPVerificationCode) as exc_info:
                    await poll_otp_value(
                        organization_id="o_test",
                        task_id="tsk_test",
                        totp_identifier=raw_identifier,
                        totp_verification_url=raw_url,
                    )

            assert exc_info.value.reason == "totp_webhook_request_failed"
            assert raw_identifier not in str(exc_info.value)
            assert raw_url not in str(exc_info.value)
            assert raw_code not in str(exc_info.value)

            retry_log = next(
                (r for r in logs if r.get("event") == "OTP fetch failed, will retry until wall-clock timeout"), None
            )
            assert retry_log is not None
            assert "totp_identifier" not in retry_log
            assert "totp_verification_url" not in retry_log

            timeout_log = next(
                (r for r in logs if r.get("event") == "Polling otp value timed out while webhook was still failing"),
                None,
            )
            assert timeout_log is not None
            assert timeout_log["otp_poll_source"] == "verification_url"
            assert timeout_log["last_error_reason"] == exc_info.value.reason
            for record in logs:
                assert raw_identifier not in repr(record)
                assert raw_url not in repr(record)
                assert raw_code not in repr(record)

    @pytest.mark.asyncio
    async def test_raises_no_otp_at_timeout_when_polls_were_clean(self) -> None:
        """When polling timed out without webhook errors (just no OTP yet), raise NoTOTPVerificationCodeFound."""
        base = datetime(2026, 1, 1, 12, 0, 0)
        utcnow_returns = [
            base,
            base + timedelta(seconds=30),
            base + timedelta(minutes=16),
            base + timedelta(minutes=16),
        ]

        with (
            patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock),
            patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock) as mock_fetch,
            patch("skyvern.services.otp_service.app") as mock_app,
            patch("skyvern.services.otp_service.settings") as mock_settings,
            patch("skyvern.services.otp_service.datetime") as mock_datetime,
        ):
            mock_datetime.utcnow.side_effect = utcnow_returns
            mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
            mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
            mock_fetch.return_value = None

            with pytest.raises(NoTOTPVerificationCodeFound):
                await poll_otp_value(
                    organization_id="o_test",
                    task_id="tsk_test",
                    totp_verification_url="https://example.com/mfa",
                )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "webhook_response, expected_diagnostics",
        [
            # Every poll answered, never with the documented body: the customer's endpoint
            # is broken, and the timeout has to say so rather than read as "no code yet".
            ((204, {}, "", False), "webhook_responses=3 http_status=204x3"),
            # Documented shape, code simply had not arrived: a plain timeout, no diagnostics.
            ((200, {"Content-Type": "application/json"}, {"verification_code": ""}, True), None),
        ],
    )
    async def test_timeout_reports_webhook_status_only_when_endpoint_never_conformed(
        self,
        webhook_response: tuple[int, dict[str, str], object, bool],
        expected_diagnostics: str | None,
    ) -> None:
        """A totp_verification_url that answers but never honors the contract must be named at timeout."""
        base = datetime(2026, 1, 1, 12, 0, 0)
        utcnow_returns = [
            base,
            base + timedelta(seconds=30),
            base + timedelta(seconds=60),
            base + timedelta(minutes=16),
            base + timedelta(minutes=16),
        ]

        with (
            patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock),
            patch("skyvern.services.otp_service._post_totp_verification_url", new_callable=AsyncMock) as mock_post,
            patch("skyvern.services.otp_service.app") as mock_app,
            patch("skyvern.services.otp_service.settings") as mock_settings,
            patch("skyvern.services.otp_service.datetime") as mock_datetime,
        ):
            mock_datetime.utcnow.side_effect = utcnow_returns
            mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
            mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
            mock_post.return_value = webhook_response

            with structlog.testing.capture_logs() as logs, pytest.raises(NoTOTPVerificationCodeFound) as exc_info:
                await poll_otp_value(
                    organization_id="o_test",
                    task_id="tsk_test",
                    totp_verification_url="https://example.com/mfa",
                )

        assert exc_info.value.webhook_diagnostics == expected_diagnostics
        (timeout,) = (record for record in logs if record["event"].startswith("Polling otp value timed out"))
        assert timeout["otp_poll_source"] == "verification_url"

    @pytest.mark.asyncio
    @patch("skyvern.services.otp_service.asyncio.sleep", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service._get_otp_value_from_url", new_callable=AsyncMock)
    @patch("skyvern.services.otp_service.app")
    @patch("skyvern.services.otp_service.settings")
    async def test_success_log_omits_raw_otp_code_and_otp_locator_fields(
        self, mock_settings: MagicMock, mock_app: MagicMock, mock_fetch: AsyncMock, mock_sleep: AsyncMock
    ) -> None:
        """The success and polling logs must not emit OTP codes, identifiers, or verification URLs."""
        import structlog.testing

        raw = "135790"
        raw_identifier = "otp@example.com"
        raw_url = "https://example.com/mfa"
        mock_settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS = 15
        mock_app.AGENT_FUNCTION.enforce_totp_identifier_credential_use = AsyncMock()
        mock_app.DATABASE.organizations.get_webhook_signing_api_key = AsyncMock(return_value=_mock_org_token())
        mock_fetch.return_value = OTPValue(value=raw, type=OTPType.TOTP)

        with structlog.testing.capture_logs() as logs:
            result = await poll_otp_value(
                organization_id="o_test",
                task_id="tsk_test",
                workflow_run_id="wr_test",
                workflow_permanent_id="wpid_test",
                totp_identifier=raw_identifier,
                totp_verification_url=raw_url,
            )

        assert result is not None
        assert result.value == raw

        for record in logs:
            assert raw not in repr(record)
            assert raw_identifier not in repr(record)
            assert raw_url not in repr(record)
            assert raw not in str(record.values())
            for value in record.values():
                assert raw not in str(value)
                assert raw_identifier not in str(value)
                assert raw_url not in str(value)
            assert "otp_value" not in record
            assert record.get("value") != raw

        success = next((r for r in logs if r.get("event") == "Got otp value"), None)
        assert success is not None
        assert success["task_id"] == "tsk_test"
        assert success["workflow_run_id"] == "wr_test"
        assert success["workflow_permanent_id"] == "wpid_test"
        assert "totp_identifier" not in success
        assert "totp_verification_url" not in success
        assert success["otp_type"] == "totp"
        assert success["otp_length"] == 6
        assert isinstance(success["otp_length"], int)
        assert str(success["otp_length"]) != raw

        polling = next((r for r in logs if r.get("event") == "Polling otp value"), None)
        assert polling is not None
        assert "totp_identifier" not in polling
        assert "totp_verification_url" not in polling
        assert raw not in str(polling.values())


def _credential_parameter(key: str) -> CredentialParameter:
    now = datetime.now(timezone.utc)
    return CredentialParameter(
        key=key,
        credential_parameter_id=f"cp_{key}",
        workflow_id="wf_test",
        credential_id=f"cred_{key}",
        created_at=now,
        modified_at=now,
    )


def _ordinary_workflow_parameter(key: str) -> WorkflowParameter:
    now = datetime.now(timezone.utc)
    return WorkflowParameter(
        key=key,
        workflow_parameter_type=WorkflowParameterType.JSON,
        workflow_parameter_id=f"wp_{key}",
        workflow_id="wf_test",
        created_at=now,
        modified_at=now,
    )


class _FakeWorkflowRunContext:
    """Stub mirroring WorkflowRunContext shape (values/secrets/parameters) for TOTP lookup.

    ``parameters`` maps each key to a real Parameter model. When omitted, every values key is
    registered as a real credential parameter (the shape the original credential-selection
    tests assume).
    """

    def __init__(
        self,
        values: dict[str, dict[str, str]],
        secrets: dict[str, str],
        parameters: dict[str, object] | None = None,
    ) -> None:
        self.values = values
        self.secrets = secrets
        if parameters is None:
            parameters = {key: _credential_parameter(key) for key in values}
        self.parameters = parameters

    # Borrow the real implementation so this stub cannot drift from production.
    is_registered_credential_parameter_key = WorkflowRunContext.is_registered_credential_parameter_key

    def totp_secret_value_key(self, totp_secret_id: str) -> str:
        return f"{totp_secret_id}_value"

    def get_original_secret_value_or_none(self, key: str) -> str | None:
        return self.secrets.get(key)


_VALID_TOTP_SEED = "JBSWY3DPEHPK3PXP"
_OTHER_TOTP_SEED = "KRSXG5DJEBKWG33SMR2A"


def _scoped_context(active: str | None) -> SkyvernContext:
    ctx = SkyvernContext(active_credential_parameter_key=active)
    return ctx


class TestTryGenerateTotpFromCredential:
    """Credential-aware lookup must scope to the credential the agent is typing into."""

    def _patch_workflow_context(self, monkeypatch: pytest.MonkeyPatch, fake: _FakeWorkflowRunContext) -> None:
        from skyvern.services import otp_service

        fake_app = SimpleNamespace(
            WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
                get_workflow_run_context=lambda _wr_id: fake,
                has_workflow_run_context=lambda _wr_id: True,
            ),
        )
        monkeypatch.setattr(otp_service, "app", fake_app)

    def test_active_credential_returns_its_own_totp(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When two credentials exist, only the active one's TOTP is generated."""
        fake = _FakeWorkflowRunContext(
            values={
                "credentials_1": {"username": "u_a", "password": "p_a"},
                "credentials": {"username": "u_b", "password": "p_b", "totp": "tot_b"},
            },
            secrets={"tot_b_value": _OTHER_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)

        with skyvern_context.scoped(_scoped_context(active="credentials_1")):
            result = try_generate_totp_from_credential("wr_test")

        assert result is None

    def test_active_credential_with_totp_returns_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeWorkflowRunContext(
            values={
                "credentials_1": {"username": "u_a", "password": "p_a"},
                "credentials": {"username": "u_b", "password": "p_b", "totp": "tot_b"},
            },
            secrets={"tot_b_value": _OTHER_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "424242")

        with skyvern_context.scoped(_scoped_context(active="credentials")):
            result = try_generate_totp_from_credential("wr_test")

        assert result is not None
        assert result.value == "424242"

    def test_active_credential_with_otpauth_uri_uses_uri_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.services import otp_service

        totp_uri = (
            "otpauth://totp/Example:user@example.com"
            "?secret=JBSWY3DPEHPK3PXP&issuer=Example&algorithm=SHA256&digits=8&period=60"
        )
        fake = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u_b", "password": "p_b", "totp": "tot_b"}},
            secrets={"tot_b_value": totp_uri},
        )
        self._patch_workflow_context(monkeypatch, fake)
        generate_totp_code_mock = MagicMock(return_value="12345678")
        monkeypatch.setattr(otp_service, "generate_totp_code", generate_totp_code_mock)

        with skyvern_context.scoped(_scoped_context(active="credentials")):
            result = try_generate_totp_from_credential("wr_test")

        assert result is not None
        assert result.value == "12345678"
        assert len(result.value) == 8
        generate_totp_code_mock.assert_called_once_with(totp_uri)

    def test_no_active_credential_with_multiple_totps_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Avoid the original bug: walking all credentials when which is active is unknown."""
        fake = _FakeWorkflowRunContext(
            values={
                "credentials_1": {"username": "u_a", "totp": "tot_a"},
                "credentials": {"username": "u_b", "totp": "tot_b"},
            },
            secrets={"tot_a_value": _VALID_TOTP_SEED, "tot_b_value": _OTHER_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)

        with skyvern_context.scoped(_scoped_context(active=None)):
            result = try_generate_totp_from_credential("wr_test")

        assert result is None

    def test_no_active_credential_with_single_totp_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Single-credential workflows still work even before any field has been typed."""
        fake = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u_b", "totp": "tot_b"}},
            secrets={"tot_b_value": _VALID_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "131313")

        with skyvern_context.scoped(_scoped_context(active=None)):
            result = try_generate_totp_from_credential("wr_test")

        assert result is not None
        assert result.value == "131313"

    def test_block_with_no_linked_credential_ignores_stale_active_key_and_run_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SKY-15181: an email-OTP block links no credential, so neither the login block's stale
        active key nor the run-wide single-candidate scan may produce a code."""
        fake = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u_b", "password": "p_b", "totp": "tot_b"}},
            secrets={"tot_b_value": _VALID_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)

        with skyvern_context.scoped(_scoped_context(active="credentials")):
            result = try_generate_totp_from_credential("wr_test", allowed_credential_parameter_keys=[])
            candidate = has_credential_totp_candidate("wr_test", allowed_credential_parameter_keys=[])

        assert result is None
        assert candidate is False

    def test_block_linked_credential_wins_over_stale_active_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stale active key from an earlier block yields to the current block's own credential."""
        fake = _FakeWorkflowRunContext(
            values={
                "login_credentials": {"username": "u_a", "password": "p_a", "totp": "tot_a"},
                "mfa_credentials": {"username": "u_b", "password": "p_b", "totp": "tot_b"},
            },
            secrets={"tot_a_value": _VALID_TOTP_SEED, "tot_b_value": _OTHER_TOTP_SEED},
        )
        self._patch_workflow_context(monkeypatch, fake)
        monkeypatch.setattr(pyotp.TOTP, "now", lambda self: "111111" if self.secret == _VALID_TOTP_SEED else "222222")

        with skyvern_context.scoped(_scoped_context(active="login_credentials")):
            result = try_generate_totp_from_credential("wr_test", allowed_credential_parameter_keys=["mfa_credentials"])

        assert result is not None
        assert result.value == "222222"

    def test_ordinary_input_dict_with_placeholder_totp_is_not_a_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ordinary run input dict with a placeholder-shaped `totp` is not a credential.

        Before the registration boundary it was the sole fallback candidate and its
        `totp` value was resolved and generated, letting an ordinary input masquerade as
        a credential-backed TOTP instead of falling through to polling.
        """
        fake = _FakeWorkflowRunContext(
            values={"user_input": {"totp": "tot_x"}},
            secrets={"tot_x_value": _VALID_TOTP_SEED},
            parameters={"user_input": _ordinary_workflow_parameter("user_input")},
        )
        self._patch_workflow_context(monkeypatch, fake)
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "111111")

        with skyvern_context.scoped(_scoped_context(active=None)):
            result = try_generate_totp_from_credential("wr_test")

        assert result is None

    def test_active_key_not_registered_credential_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stale/arbitrary active key pointing at an ordinary dict cannot bypass the boundary."""
        fake = _FakeWorkflowRunContext(
            values={"user_input": {"totp": "tot_x"}},
            secrets={"tot_x_value": _VALID_TOTP_SEED},
            parameters={"user_input": _ordinary_workflow_parameter("user_input")},
        )
        self._patch_workflow_context(monkeypatch, fake)

        with skyvern_context.scoped(_scoped_context(active="user_input")):
            result = try_generate_totp_from_credential("wr_test")

        assert result is None

    def test_registered_credential_parameter_generates_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A registered credential parameter with a TOTP secret still generates normally."""
        fake = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u", "totp": "tot_b"}},
            secrets={"tot_b_value": _VALID_TOTP_SEED},
            parameters={"credentials": _credential_parameter("credentials")},
        )
        self._patch_workflow_context(monkeypatch, fake)
        monkeypatch.setattr(pyotp.TOTP, "now", lambda _self: "246810")

        with skyvern_context.scoped(_scoped_context(active=None)):
            result = try_generate_totp_from_credential("wr_test")

        assert result is not None
        assert result.value == "246810"

    def test_workflow_run_id_none_returns_none(self) -> None:
        assert try_generate_totp_from_credential(None) is None


@pytest.mark.usefixtures("public_dns")
class TestPostTotpVerificationUrlSeam:
    """`_post_totp_verification_url` must route through app.AGENT_FUNCTION so the
    cloud override can egress via the NAT proxy (static IP), like webhook/file-upload."""

    @pytest.mark.asyncio
    async def test_routes_through_agent_function_and_adapts_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        seam = AsyncMock(
            return_value=TOTPVerificationResponse(
                status_code=200,
                body='{"verification_code": "123456"}',
                headers={"content-type": "application/json"},
            )
        )
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, body, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={"X-Sig": "abc"},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is True
        assert body == {"verification_code": "123456"}
        seam.assert_awaited_once()
        kwargs = seam.await_args.kwargs
        assert kwargs["url"] == "https://example.com/totp"
        assert kwargs["payload"] == "{}"
        assert kwargs["headers"] == {"X-Sig": "abc"}
        assert kwargs["organization_id"] == "o_test"

    @pytest.mark.asyncio
    async def test_non_json_response_marks_is_json_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        seam = AsyncMock(
            return_value=TOTPVerificationResponse(
                status_code=200,
                body="not a json body",
                headers={"content-type": "text/plain"},
            )
        )
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, body, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is False
        assert body == "not a json body"

    @pytest.mark.asyncio
    async def test_json_body_with_non_json_content_type_marks_is_json_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit non-JSON Content-Type must trump the JSON-shaped body so a
        misconfigured customer endpoint still trips the non-JSON contract error
        downstream instead of being silently accepted."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        seam = AsyncMock(
            return_value=TOTPVerificationResponse(
                status_code=200,
                body='{"verification_code": "123456"}',
                headers={"content-type": "text/plain"},
            )
        )
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, body, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is False
        assert body == '{"verification_code": "123456"}'

    @pytest.mark.asyncio
    async def test_missing_content_type_falls_through_to_optimistic_json_parse(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """NATEgressProxyClient.deliver_webhook doesn't preserve upstream response
        headers, so the proxy path produces TOTPVerificationResponse(headers={}).
        The helper must still parse a JSON-shaped body as JSON in that case."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        seam = AsyncMock(
            return_value=TOTPVerificationResponse(
                status_code=200,
                body='{"verification_code": "123456"}',
                headers={},
            )
        )
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, body, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is True
        assert body == {"verification_code": "123456"}

    @pytest.mark.asyncio
    async def test_retries_then_raises_on_persistent_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx

        from skyvern.services import otp_service

        seam = AsyncMock(side_effect=httpx.ConnectError("boom"))
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        with pytest.raises(otp_service._TOTPWebhookRequestError):
            await otp_service._post_totp_verification_url(
                url="https://example.com/totp",
                signed_payload="{}",
                headers={},
                organization_id="o_test",
                max_attempts=2,
                retry_timeout=0,
            )

        assert seam.await_count == 2

    @pytest.mark.asyncio
    async def test_body_with_literal_control_chars_recovers_as_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A customer that relays a raw multi-line OTP email into
        ``verification_code`` produces a body with literal newlines, which strict
        JSON rejects. The helper must still recover it as a JSON object so the
        downstream extractor can read the field instead of failing the login."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        raw_email = "Verification Code\r\nYour one-time passcode is 123456\r\nThanks"
        body = '{\r\n  "task_id": "tsk_1",\r\n  "verification_code": "' + raw_email + '"\r\n}'
        seam = AsyncMock(return_value=TOTPVerificationResponse(status_code=200, body=body, headers={}))
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, parsed, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is True
        assert isinstance(parsed, dict)
        assert parsed["verification_code"] == raw_email

    @pytest.mark.asyncio
    async def test_body_with_unescaped_quotes_recovers_verification_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When the relayed email contains unescaped quotes, even lenient JSON
        parsing fails. The helper must best-effort recover the verification_code
        field so the downstream LLM extractor can still pull the code."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        raw_email = 'Your "one-time" passcode is 123456'
        body = '{"task_id": "tsk_1", "verification_code": "' + raw_email + '"}'
        seam = AsyncMock(return_value=TOTPVerificationResponse(status_code=200, body=body, headers={}))
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, parsed, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is True
        assert isinstance(parsed, dict)
        assert parsed["verification_code"] == raw_email

    @pytest.mark.asyncio
    async def test_truly_non_json_body_still_marks_is_json_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A body with no recoverable verification_code (e.g. an HTML error page)
        must still trip the non-JSON contract path so genuinely broken
        integrations stay visible to operators."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        seam = AsyncMock(
            return_value=TOTPVerificationResponse(
                status_code=200,
                body="<html><body>Service Unavailable</body></html>",
                headers={},
            )
        )
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, body, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is False
        assert body == "<html><body>Service Unavailable</body></html>"

    @pytest.mark.asyncio
    async def test_forwarded_email_payload_recovers_verification_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Mirrors a real-world payload shape: a customer relays an entire
        forwarded OTP email (multi-line, with literal CRLF line breaks) into
        verification_code. The literal control characters make it invalid strict
        JSON, but the helper must still recover the field so the downstream LLM
        extractor can read the code instead of terminating the login."""
        from skyvern.forge.agent_functions import TOTPVerificationResponse
        from skyvern.services import otp_service

        email_lines = [
            "Fw: Verification Code - Your Example Business One-Time Passcode for Secure Account Login",
            "",
            "Example Company",
            "www.example.comhttps://www.example.com",
            "",
            "CONFIDENTIALITY NOTICE: This e-mail and any attachments are intended only for the named "
            "recipient. If you received this in error, please notify the sender and delete it.",
            "",
            "________________________________",
            "From: Example Business noreply@mail.example.com",
            "Sent: Wednesday, June 3, 2026 11:01 AM",
            "Subject: Verification Code - Your Example Business One-Time Passcode for Secure Account Login",
            "",
            "WARNING! EXTERNAL EMAIL: Please confirm its authenticity before acting on any requests.",
            "________________________________",
            "[Verification Code]",
            "",
            "Hello Jane Doe,",
            "",
            "You requested to verify your Example Business account.",
            "",
            "[Verified]      Your verification code is: 123456",
            "",
            "[Important]     For your security, this code expires 10 minutes after it is requested.",
            "",
            "Terms of Use https://example.com/legal/terms | Your Privacy Center https://example.com/privacy",
            "(c) 2026 Example Corp. All rights reserved.",
            "",
        ]
        email = "\r\n".join(email_lines)
        body = '{\r\n  "task_id": "t_123123123",\r\n  "verification_code": "' + email + '"\r\n}'
        seam = AsyncMock(return_value=TOTPVerificationResponse(status_code=200, body=body, headers={}))
        monkeypatch.setattr(
            otp_service.app, "AGENT_FUNCTION", SimpleNamespace(post_totp_verification_request=seam), raising=False
        )

        status, _headers, parsed, is_json = await otp_service._post_totp_verification_url(
            url="https://example.com/totp",
            signed_payload="{}",
            headers={},
            organization_id="o_test",
            retry_timeout=0,
        )

        assert status == 200
        assert is_json is True
        assert isinstance(parsed, dict)
        assert parsed["task_id"] == "t_123123123"
        assert parsed["verification_code"] == email
        assert "123456" in parsed["verification_code"]


@pytest.mark.asyncio
@pytest.mark.parametrize("otp_request_id", [None, "otpr_test"])
async def test_get_otp_value_from_db_forwards_created_after(
    monkeypatch: pytest.MonkeyPatch, otp_request_id: str | None
) -> None:
    """_get_otp_value_from_db forwards created_after so the DB query can disqualify pre-run codes."""
    started_at = datetime(2026, 6, 8, 20, 3, 0)
    calls: list[dict[str, object]] = []

    async def read_or_claim(**kwargs: object) -> list[object] | SimpleNamespace:
        calls.append(kwargs)
        if otp_request_id is None:
            return []
        return SimpleNamespace(
            totp_code_id="otp_marked",
            code="111111",
            otp_type=OTPType.TOTP,
            source=None,
        )

    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = read_or_claim
        mock_app.DATABASE.otp.claim_otp_code = read_or_claim
        mock_app.DATABASE.otp.reject_claimed_otp_code = AsyncMock(return_value=True)
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.com",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            otp_request_id=otp_request_id,
            created_after=started_at,
            rejected_code_hash=hashlib.sha256(b"111111").hexdigest() if otp_request_id else None,
        )

    assert result is None
    assert len(calls) == 1
    assert calls[0]["created_after"] == started_at
    assert calls[0]["workflow_run_id"] == "wr_test"
    if otp_request_id is None:
        assert calls[0]["include_unscoped_workflow_run"] is True
    else:
        assert calls[0]["task_id"] == "tsk_test"
        assert calls[0]["otp_request_id"] == "otpr_test"
        mock_app.DATABASE.otp.reject_claimed_otp_code.assert_awaited_once_with(
            totp_code_id="otp_marked",
            organization_id="o_test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
        )


@pytest.mark.asyncio
async def test_get_otp_value_from_db_scopes_query_to_workflow_run_when_provided() -> None:
    """Run-scoped polling prefers exact rows but keeps unscoped email/SMS pushes eligible."""
    unscoped = SimpleNamespace(
        totp_code_id="otp_unscoped",
        totp_identifier="otp@example.com",
        code="111111",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 4, 0),
        workflow_run_id=None,
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )
    other_run = SimpleNamespace(
        totp_code_id="otp_other_run",
        totp_identifier="otp@example.com",
        code="333333",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 5, 0),
        workflow_run_id="wr_other",
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )
    scoped = SimpleNamespace(
        totp_code_id="otp_scoped",
        totp_identifier="otp@example.com",
        code="222222",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 6, 0),
        workflow_run_id="wr_test",
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )

    async def get_otp_codes(**kwargs: object) -> list[SimpleNamespace]:
        assert kwargs["workflow_run_id"] == "wr_test"
        assert kwargs["include_unscoped_workflow_run"] is True
        return [other_run, scoped, unscoped]

    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(side_effect=get_otp_codes)
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.com",
            workflow_run_id="wr_test",
            created_after=datetime(2026, 6, 8, 20, 3, 0),
        )

    assert result == OTPValue(value="222222", type=OTPType.TOTP)
    mock_app.DATABASE.otp.get_otp_codes.assert_awaited_once()
    assert mock_app.DATABASE.otp.get_otp_codes.await_args.kwargs["workflow_run_id"] == "wr_test"
    assert mock_app.DATABASE.otp.get_otp_codes.await_args.kwargs["include_unscoped_workflow_run"] is True


@pytest.mark.asyncio
async def test_get_otp_value_from_db_allows_unscoped_code_for_run_scoped_poll() -> None:
    unscoped = SimpleNamespace(
        totp_code_id="otp_unscoped",
        totp_identifier="otp@example.com",
        code="111111",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 4, 0),
        workflow_run_id=None,
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )
    other_run = SimpleNamespace(
        totp_code_id="otp_other_run",
        totp_identifier="otp@example.com",
        code="333333",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 5, 0),
        workflow_run_id="wr_other",
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )
    get_otp_codes = AsyncMock(return_value=[other_run, unscoped])

    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = get_otp_codes
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.com",
            workflow_run_id="wr_test",
            created_after=datetime(2026, 6, 8, 20, 3, 0),
        )

    assert result == OTPValue(value="111111", type=OTPType.TOTP)
    assert get_otp_codes.await_args.kwargs["workflow_run_id"] == "wr_test"
    assert get_otp_codes.await_args.kwargs["include_unscoped_workflow_run"] is True


@pytest.mark.asyncio
async def test_get_otp_value_from_db_preserves_unscoped_lookup_without_workflow_run() -> None:
    unscoped = SimpleNamespace(
        totp_code_id="otp_unscoped",
        totp_identifier="otp@example.com",
        code="111111",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 6, 8, 20, 4, 0),
        workflow_run_id=None,
        workflow_id=None,
        task_id=None,
        source=None,
        expired_at=None,
    )
    get_otp_codes = AsyncMock(return_value=[unscoped])

    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = get_otp_codes
        result = await _get_otp_value_from_db("o_test", "otp@example.com")

    assert result == OTPValue(value="111111", type=OTPType.TOTP)
    assert get_otp_codes.await_args.kwargs["workflow_run_id"] is None
    assert get_otp_codes.await_args.kwargs["include_unscoped_workflow_run"] is False


def _parsed_otp_row(
    *,
    totp_code_id: str,
    content: str,
    code: str,
    otp_type: OTPType,
    created_at: datetime = datetime(2026, 7, 30, 12, 0, 0),
    workflow_run_id: str | None = None,
    task_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        totp_code_id=totp_code_id,
        totp_identifier="otp@example.test",
        content=content,
        code=code,
        otp_type=otp_type,
        created_at=created_at,
        workflow_run_id=workflow_run_id,
        workflow_id=None,
        task_id=task_id,
        source=None,
        expired_at=None,
    )


@pytest.mark.asyncio
async def test_get_otp_value_from_db_reparses_mismatched_parsed_content_for_expected_type() -> None:
    mixed_content = "Your code is 123456. Or verify at https://example.test/login"
    parsed = _parsed_otp_row(
        totp_code_id="otp_parsed",
        content=mixed_content,
        code="123456",
        otp_type=OTPType.TOTP,
    )
    expected = OTPValue(value="https://example.test/login", type=OTPType.MAGIC_LINK)
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(return_value=expected)) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[parsed])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock()
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=otp_service.RawOTPVerificationContext(),
        )

    assert result == expected
    parse.assert_awaited_once_with(mixed_content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_awaited_once()
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_otp_value_from_db_reparses_newer_mismatch_before_older_matching_type() -> None:
    newest_content = "Your new code is 123456. Or verify at https://example.test/new-login"
    newest = _parsed_otp_row(
        totp_code_id="otp_totp",
        content=newest_content,
        code="123456",
        otp_type=OTPType.TOTP,
    )
    older = _parsed_otp_row(
        totp_code_id="otp_magic_link",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
    )
    expected = OTPValue(value="https://example.test/new-login", type=OTPType.MAGIC_LINK)
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(return_value=expected)) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[newest, older])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=otp_service.RawOTPVerificationContext(),
        )

    assert result == expected
    parse.assert_awaited_once_with(newest_content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_otp_value_from_db_uses_actual_recency_across_scoped_and_unscoped_rows() -> None:
    older_scoped = _parsed_otp_row(
        totp_code_id="otp_old_scoped",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
        created_at=datetime(2026, 7, 30, 12, 0, 0),
        workflow_run_id="wr_test",
    )
    newer_unscoped_content = "Your new code is 123456. Or verify at https://example.test/new-login"
    newer_unscoped = _parsed_otp_row(
        totp_code_id="otp_new_unscoped",
        content=newer_unscoped_content,
        code="123456",
        otp_type=OTPType.TOTP,
        created_at=datetime(2026, 7, 30, 12, 1, 0),
    )
    expected = OTPValue(value="https://example.test/new-login", type=OTPType.MAGIC_LINK)
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(return_value=expected)) as parse,
    ):
        # The repository prioritizes scoped rows before unscoped rows, even
        # when the unscoped forwarded message is newer.
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[older_scoped, newer_unscoped])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            workflow_run_id="wr_test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=otp_service.RawOTPVerificationContext(),
        )

    assert result == expected
    parse.assert_awaited_once_with(newer_unscoped_content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_otp_value_from_db_falls_back_after_newer_content_lacks_expected_type() -> None:
    newest = _parsed_otp_row(
        totp_code_id="otp_totp",
        content="Your new code is 123456.",
        code="123456",
        otp_type=OTPType.TOTP,
    )
    older = _parsed_otp_row(
        totp_code_id="otp_magic_link",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
    )
    context = otp_service.RawOTPVerificationContext()
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch(
            "skyvern.services.otp_service.parse_otp_login",
            new=AsyncMock(return_value=OTPValue(value="123456", type=OTPType.TOTP)),
        ) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[newest, older])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=context,
        )

    assert result == OTPValue(value="https://example.test/old-login", type=OTPType.MAGIC_LINK)
    parse.assert_awaited_once_with(newest.content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    assert context.readings == {("otp_totp", OTPType.MAGIC_LINK): 1}
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_otp_value_from_db_retries_newer_content_after_transient_parse_failure() -> None:
    newest = _parsed_otp_row(
        totp_code_id="otp_totp",
        content="Your new code is 123456. Or verify at https://example.test/new-login",
        code="123456",
        otp_type=OTPType.TOTP,
    )
    older = _parsed_otp_row(
        totp_code_id="otp_magic_link",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
    )
    context = otp_service.RawOTPVerificationContext()
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(side_effect=RuntimeError)),
        structlog.testing.capture_logs() as logs,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[newest, older])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=context,
        )

    assert result is None
    assert context.misses == set()
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_awaited_once()
    failure_log = next(record for record in logs if record.get("event") == "Parsed OTP content reparse failed")
    assert failure_log["exception_type"] == "RuntimeError"
    assert "exc_info" not in failure_log


@pytest.mark.asyncio
async def test_get_otp_value_from_db_retries_unchecked_newer_content_after_attempt_limit() -> None:
    newer = [
        _parsed_otp_row(
            totp_code_id=f"otp_totp_{index}",
            content=f"Your new code is 12345{index}.",
            code=f"12345{index}",
            otp_type=OTPType.TOTP,
        )
        for index in range(4)
    ]
    older = _parsed_otp_row(
        totp_code_id="otp_magic_link",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
    )
    expected = OTPValue(value="https://example.test/new-login", type=OTPType.MAGIC_LINK)
    context = otp_service.RawOTPVerificationContext()
    parse = AsyncMock(
        side_effect=[OTPValue(value=f"12345{index}", type=OTPType.TOTP) for index in range(3)] + [expected]
    )
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=parse),
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[*newer, older])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        first_result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=context,
        )
        second_result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=context,
        )

    assert first_result is None
    assert second_result == expected
    assert parse.await_count == 4
    assert context.readings == {(f"otp_totp_{index}", OTPType.MAGIC_LINK): 1 for index in range(3)}
    assert mock_app.DATABASE.otp.get_raw_otp_codes.await_count == 2


_POLL_STARTED = datetime(2026, 7, 30, 12, 0, 0)
_STORED_LINK = "https://example.test/careers/activate/synthetictoken4567/"
_RESENT_LINK = "https://example.test/careers/activate/synthetictoken8901/"
# A bare link the store cleaned: an HTML-escaped query separator decoded, a trailing period dropped.
_ESCAPED_LINK_CONTENT = "https://example.test/careers/activate?u=alex&amp;t=synthetictoken4567."
_CLEANED_LINK = "https://example.test/careers/activate?u=alex&t=synthetictoken4567"
_SURFACE_LINKS = MagicLinkSurfacing(created_after=_POLL_STARTED, spent_values=frozenset())
# 07:00 at UTC-5 is 12:00 UTC: an aware anchor must be compared in UTC, not by its wall-clock digits.
_UTC_MINUS_5 = timezone(timedelta(hours=-5))


def _stored_link(
    *,
    seconds: int = 5,
    link: str = _STORED_LINK,
    content: str | None = None,
    workflow_run_id: str | None = "wr_test",
    task_id: str | None = None,
) -> SimpleNamespace:
    return _parsed_otp_row(
        totp_code_id=f"otp_link_{seconds}",
        content=link if content is None else content,
        code=link,
        otp_type=OTPType.MAGIC_LINK,
        created_at=_POLL_STARTED + timedelta(seconds=seconds),
        workflow_run_id=workflow_run_id,
        task_id=task_id,
    )


def _stored_code(code: str, *, seconds: int) -> SimpleNamespace:
    return _parsed_otp_row(
        totp_code_id=f"otp_{code}",
        content=code,
        code=code,
        otp_type=OTPType.TOTP,
        created_at=_POLL_STARTED + timedelta(seconds=seconds),
        workflow_run_id="wr_test",
    )


_LINK = OTPValue(value=_STORED_LINK, type=OTPType.MAGIC_LINK)
_CODE = OTPValue(value="482913", type=OTPType.TOTP)
_NO_PARSE_CREDIT = otp_service.InsufficientCreditsForOTPParse()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "reparsed", "surfacing", "rejected_code", "expected"),
    [
        pytest.param([_stored_link()], None, None, None, None, id="off_unless_the_caller_opts_in"),
        pytest.param([_stored_link()], _NO_PARSE_CREDIT, _SURFACE_LINKS, None, _LINK, id="bare_link_needs_no_parse"),
        pytest.param(
            [_stored_link(workflow_run_id=None, task_id="tsk_test")],
            _NO_PARSE_CREDIT,
            _SURFACE_LINKS,
            None,
            _LINK,
            id="bare_task_scoped_link",
        ),
        pytest.param(
            [_stored_link(seconds=5), _stored_code("482913", seconds=10)],
            None,
            _SURFACE_LINKS,
            None,
            _CODE,
            id="newer_code_beats_older_link",
        ),
        pytest.param(
            [_stored_code("48291", seconds=5), _stored_link(seconds=6)],
            None,
            _SURFACE_LINKS,
            None,
            _LINK,
            id="link_one_second_after_a_short_value_wins",
        ),
        pytest.param(
            [_stored_code("482913", seconds=5), _stored_link(seconds=10)],
            None,
            MagicLinkSurfacing(created_after=_POLL_STARTED, spent_values=frozenset({_STORED_LINK})),
            None,
            _CODE,
            id="spent_link_falls_back_to_older_code",
        ),
        pytest.param(
            [_stored_link(seconds=5), _stored_link(seconds=60, link=_RESENT_LINK)],
            None,
            MagicLinkSurfacing(created_after=_POLL_STARTED, spent_values=frozenset({_RESENT_LINK})),
            None,
            None,
            id="spent_link_retires_the_older_link_it_replaced",
        ),
        pytest.param(
            [_stored_link(link=_CLEANED_LINK, content=_ESCAPED_LINK_CONTENT)],
            _NO_PARSE_CREDIT,
            _SURFACE_LINKS,
            None,
            OTPValue(value=_CLEANED_LINK, type=OTPType.MAGIC_LINK),
            id="bare_link_the_store_cleaned_needs_no_parse",
        ),
        pytest.param(
            [_stored_link(content=f"Hi Alex Demo, your code is 482913. Or confirm here: {_STORED_LINK}")],
            _CODE,
            _SURFACE_LINKS,
            None,
            _CODE,
            id="email_with_a_code_and_a_link_yields_the_code",
        ),
        pytest.param(
            [
                _stored_link(
                    content=f"Hi Alex Demo, confirm your account: {_STORED_LINK} Help: https://example.test/help"
                )
            ],
            None,
            _SURFACE_LINKS,
            None,
            _LINK,
            id="email_with_only_a_link_yields_the_link",
        ),
        pytest.param(
            [_stored_link(content=f"Hi Alex Demo, your code is 482913. Or confirm here: {_STORED_LINK}")],
            _CODE,
            _SURFACE_LINKS,
            "482913",
            _LINK,
            id="email_whose_code_was_rejected_yields_the_link",
        ),
        pytest.param(
            [_stored_link(content=f"Hi Alex Demo, your code is 482913. Or confirm here: {_STORED_LINK}")],
            _NO_PARSE_CREDIT,
            _SURFACE_LINKS,
            None,
            _LINK,
            id="email_with_a_code_and_a_link_yields_the_link_without_parse_credit",
        ),
        pytest.param(
            [_stored_link(content=f"Hi Alex Demo, your code is 482913. Or confirm here: {_STORED_LINK}")],
            RuntimeError("transient parser failure"),
            _SURFACE_LINKS,
            None,
            None,
            id="email_with_a_code_and_a_link_retries_a_transient_parse_failure",
        ),
        pytest.param(
            [_stored_link(seconds=5)],
            None,
            MagicLinkSurfacing(
                created_after=datetime(2026, 7, 30, 7, 0, 0, tzinfo=_UTC_MINUS_5), spent_values=frozenset()
            ),
            None,
            _LINK,
            id="aware_anchor_before_the_link",
        ),
        pytest.param(
            [_stored_link(seconds=5)],
            None,
            MagicLinkSurfacing(
                created_after=datetime(2026, 7, 30, 7, 0, 10, tzinfo=_UTC_MINUS_5), spent_values=frozenset()
            ),
            None,
            None,
            id="aware_anchor_after_the_link",
        ),
    ],
)
async def test_code_poll_hands_back_only_a_fresh_unspent_link_bound_to_this_run(
    rows: list[SimpleNamespace],
    reparsed: OTPValue | Exception | None,
    surfacing: MagicLinkSurfacing | None,
    rejected_code: str | None,
    expected: OTPValue | None,
) -> None:
    # A caller that can open links opts in to receiving a stored link while it waits for a code; every
    # other caller keeps the old answer. The newest usable value of either type wins, and an email holding
    # both a code and a link still yields the code.
    parse = AsyncMock(side_effect=reparsed) if isinstance(reparsed, Exception) else AsyncMock(return_value=reparsed)
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=parse),
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=rows)
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            task_id="tsk_test",
            workflow_run_id="wr_test",
            expected_otp_type=OTPType.TOTP,
            raw_context=otp_service.RawOTPVerificationContext(),
            rejected_code_hash=hashlib.sha256(rejected_code.encode()).hexdigest() if rejected_code else None,
            surface_magic_link=surfacing,
        )

    assert result == expected


def _raw_otp_row(
    totp_code_id: str = "otp_raw",
    task_id: str | None = None,
    created_at: datetime = datetime(2026, 7, 30, 12, 0, 0),
) -> SimpleNamespace:
    return SimpleNamespace(
        totp_code_id=totp_code_id,
        totp_identifier="otp@example.test",
        content="open the sign-in link",
        created_at=created_at,
        workflow_run_id=None,
        workflow_id=None,
        task_id=task_id,
        source=None,
        expired_at=None,
    )


@pytest.mark.asyncio
async def test_get_otp_value_from_db_counts_rows_the_filters_drop() -> None:
    expired = _raw_otp_row(totp_code_id="otp_expired")
    expired.expired_at = datetime(2020, 1, 1)
    other_run = _parsed_otp_row(
        totp_code_id="otp_other_run",
        content="Your code is 123456.",
        code="123456",
        otp_type=OTPType.TOTP,
        workflow_run_id="wr_other",
    )
    context = otp_service.RawOTPVerificationContext()
    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[other_run])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[expired])
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            workflow_run_id="wr_test",
            expected_otp_type=OTPType.TOTP,
            raw_context=context,
        )

    assert result is None
    assert context.seen_row_ids == {"otp_expired", "otp_other_run"}
    assert context.store_queried is True


@pytest.mark.asyncio
async def test_a_wait_reads_each_stored_message_three_times_and_unread_ones_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches a wait that never reads a misread message again, or that takes an old code while a newer one waits."""
    limit = otp_service._RAW_OTP_REPARSE_LIMIT
    rows = [
        _raw_otp_row(totp_code_id=f"otp_{index}", created_at=datetime(2026, 7, 30, 12, index, 0))
        for index in range(limit + 2)
    ]
    for row in rows:
        row.content = row.totp_code_id
    newest_first = [row.totp_code_id for row in reversed(rows)]
    context = otp_service.RawOTPVerificationContext()
    read: list[str] = []

    async def fake_parse_otp_login(content: str, *_args: object, **_kwargs: object) -> None:
        read.append(content)

    monkeypatch.setattr(otp_service, "parse_otp_login", fake_parse_otp_login)
    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=rows)
        for tick in range(14):
            result = await _get_otp_value_from_db(
                "o_test",
                "otp@example.test",
                expected_otp_type=OTPType.MAGIC_LINK,
                raw_context=context,
            )
            assert result is None
            if tick == 0:
                assert read == newest_first[:limit]
                assert len(context.seen_row_ids) == len(rows)

    rereads = otp_service._STORED_OTP_MAX_READINGS - 1
    assert read == newest_first + [row_id for row_id in newest_first for _ in range(rereads)]


@pytest.mark.asyncio
async def test_newer_raw_message_is_reparsed_before_older_parsed_value() -> None:
    older_parsed = _parsed_otp_row(
        totp_code_id="otp_old_parsed",
        content="https://example.test/old-login",
        code="https://example.test/old-login",
        otp_type=OTPType.MAGIC_LINK,
        created_at=datetime(2026, 7, 30, 12, 0, 0),
    )
    newer_raw = _raw_otp_row(
        totp_code_id="otp_new_raw",
        created_at=datetime(2026, 7, 30, 12, 1, 0),
    )
    expected = OTPValue(value="https://example.test/new-login", type=OTPType.MAGIC_LINK)
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(return_value=expected)) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[older_parsed])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[newer_raw])
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock(return_value=SimpleNamespace())
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=otp_service.RawOTPVerificationContext(),
        )

    assert result == expected
    parse.assert_awaited_once_with(newer_raw.content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_awaited_once_with(
        totp_code_id=newer_raw.totp_code_id,
        organization_id="o_test",
        code=expected.value,
        otp_type=OTPType.MAGIC_LINK,
    )


@pytest.mark.asyncio
async def test_raw_otp_reparse_promotes_expected_type() -> None:
    raw = _raw_otp_row()
    ineligible = [SimpleNamespace(**(vars(raw) | {"totp_code_id": f"skip_{i}", "task_id": "other"})) for i in range(3)]
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch(
            "skyvern.services.otp_service.parse_otp_login",
            new=AsyncMock(return_value=OTPValue(value="https://example.test/login", type=OTPType.MAGIC_LINK)),
        ) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[*ineligible, raw])
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock(return_value=SimpleNamespace())
        result = await _get_otp_value_from_db(
            "o_test",
            "otp@example.test",
            expected_otp_type=OTPType.MAGIC_LINK,
            raw_context=otp_service.RawOTPVerificationContext(),
        )
    assert result == OTPValue(value="https://example.test/login", type=OTPType.MAGIC_LINK)
    parse.assert_awaited_once_with(raw.content, "o_test", enforced_otp_type=OTPType.MAGIC_LINK, reading=1)
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_otp_reparse_exception_retries_without_negative_cache() -> None:
    raw, context = _raw_otp_row(), otp_service.RawOTPVerificationContext()
    parsed = OTPValue(value="https://example.test/login", type=OTPType.MAGIC_LINK)
    kwargs = {"expected_otp_type": OTPType.MAGIC_LINK, "raw_context": context}
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=AsyncMock(side_effect=[RuntimeError, parsed])),
        structlog.testing.capture_logs() as logs,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[raw])
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock(return_value=SimpleNamespace())
        assert await _get_otp_value_from_db("o_test", "otp@example.test", **kwargs) is None
        assert context.misses == set()
        assert await _get_otp_value_from_db("o_test", "otp@example.test", **kwargs) == parsed
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_awaited_once()
    failure_log = next(record for record in logs if record.get("event") == "Raw OTP reparse failed")
    assert failure_log["exception_type"] == "RuntimeError"
    assert "exc_info" not in failure_log


@pytest.mark.asyncio
async def test_raw_otp_reparse_rechecks_after_credit_recovers_without_failure_log() -> None:
    raw, context = _raw_otp_row(), otp_service.RawOTPVerificationContext()
    parsed = OTPValue(value="https://example.test/login", type=OTPType.MAGIC_LINK)
    kwargs = {"expected_otp_type": OTPType.MAGIC_LINK, "raw_context": context}
    parse = AsyncMock(side_effect=[otp_service.InsufficientCreditsForOTPParse, parsed])
    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch("skyvern.services.otp_service.parse_otp_login", new=parse),
        structlog.testing.capture_logs() as logs,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(return_value=[raw])
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock()
        assert await _get_otp_value_from_db("o_test", "otp@example.test", **kwargs) is None
        assert await _get_otp_value_from_db("o_test", "otp@example.test", **kwargs) == parsed

    assert parse.await_count == 2
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_awaited_once()
    assert all(record.get("event") != "Raw OTP reparse failed" for record in logs)


@pytest.mark.asyncio
async def test_raw_otp_wrong_type_is_negative_cached_per_session() -> None:
    rows = [_raw_otp_row(f"otp_raw_{index}") for index in range(4)]
    context = otp_service.RawOTPVerificationContext()

    async def get_raw_otp_codes(**kwargs: object) -> list[SimpleNamespace]:
        excluded_ids = kwargs["excluded_ids"]
        return [row for row in rows if row.totp_code_id not in excluded_ids][:3]

    with (
        patch("skyvern.services.otp_service.app") as mock_app,
        patch(
            "skyvern.services.otp_service.parse_otp_login",
            new=AsyncMock(return_value=OTPValue(value="123456", type=OTPType.TOTP)),
        ) as parse,
    ):
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock(side_effect=get_raw_otp_codes)
        mock_app.DATABASE.otp.promote_raw_otp_code = AsyncMock()
        for _ in range(12):
            assert (
                await _get_otp_value_from_db(
                    "o_test",
                    "otp@example.test",
                    expected_otp_type=OTPType.MAGIC_LINK,
                    raw_context=context,
                )
                is None
            )
    assert parse.await_count == 4 * otp_service._STORED_OTP_MAX_READINGS
    mock_app.DATABASE.otp.promote_raw_otp_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_otp_rows_are_skipped_without_expected_type() -> None:
    with patch("skyvern.services.otp_service.app") as mock_app:
        mock_app.DATABASE.otp.get_otp_codes = AsyncMock(return_value=[])
        mock_app.DATABASE.otp.get_raw_otp_codes = AsyncMock()
        assert await _get_otp_value_from_db("o_test", "otp@example.test") is None
    mock_app.DATABASE.otp.get_raw_otp_codes.assert_not_awaited()


@pytest.mark.parametrize(
    ("expected_otp_type", "expected"),
    [
        (OTPType.MAGIC_LINK, False),
        (OTPType.TOTP, True),
        (None, True),
    ],
)
def test_has_otp_source_credential_totp_candidate_gated_on_expected_type(
    monkeypatch: pytest.MonkeyPatch, expected_otp_type: OTPType | None, expected: bool
) -> None:
    # A credential-TOTP candidate can only ever yield a TOTP code, so it must not count as a
    # source when the caller expects a magic link.
    task = SimpleNamespace(
        navigation_payload=None,
        totp_verification_url=None,
        totp_identifier=None,
        organization_id="o_1",
        workflow_run_id="wr_1",
    )
    monkeypatch.setattr(otp_service, "has_credential_totp_candidate", lambda run_id, *a, **k: True)

    assert otp_service.has_otp_source(task, expected_otp_type=expected_otp_type) is expected


class TestScopeSuppressionRegressionSentinel:
    """SKY-15181 rollout: a workflow that accidentally relied on a cross-block credential (and has
    no polling fallback) must emit the facetable sentinel when scoping suppresses it — the only
    signal separating an intended fallthrough-to-polling from a run that used to pass and now fails."""

    def _armed_run_context(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeWorkflowRunContext(
            values={"credentials": {"username": "u", "password": "p", "totp": "tot_b"}},
            secrets={"tot_b_value": _VALID_TOTP_SEED},
        )
        fake_app = SimpleNamespace(
            WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
                get_workflow_run_context=lambda _wr_id: fake,
                has_workflow_run_context=lambda _wr_id: True,
            ),
        )
        monkeypatch.setattr(otp_service, "app", fake_app)

    def _task(self, totp_verification_url: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            task_id="tsk_test",
            otp_request_id=None,
            url="https://example.com/login",
            workflow_run_id="wr_test",
            organization_id="o_test",
            totp_verification_url=totp_verification_url,
            totp_identifier=None,
            navigation_payload=None,
        )

    @pytest.mark.asyncio
    async def test_no_fallback_suppression_warns_from_resolver_and_offer_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._armed_run_context(monkeypatch)
        with skyvern_context.scoped(_scoped_context(active="credentials")):
            with structlog.testing.capture_logs() as logs:
                result = await resolve_otp_value(self._task(), allowed_credential_parameter_keys=[])
                offered = otp_service.has_otp_source(
                    self._task(), expected_otp_type=OTPType.TOTP, allowed_credential_parameter_keys=[]
                )
        assert result is None and offered is False
        sentinel = [r for r in logs if r["event"] == otp_service.SCOPE_SUPPRESSED_LEGACY_CREDENTIAL_EVENT]
        assert len(sentinel) == 2
        assert sentinel[0]["log_level"] == "warning"

    @pytest.mark.asyncio
    async def test_webhook_fallback_or_unscoped_run_stays_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._armed_run_context(monkeypatch)
        polled = OTPValue(value="654321", type=OTPType.TOTP)
        monkeypatch.setattr(otp_service, "poll_otp_value", AsyncMock(return_value=polled))
        fake_db = SimpleNamespace(
            workflow_runs=SimpleNamespace(get_workflow_run=AsyncMock(return_value=None)),
        )
        otp_service.app.DATABASE = fake_db
        with skyvern_context.scoped(_scoped_context(active="credentials")):
            with structlog.testing.capture_logs() as logs:
                with_webhook = await resolve_otp_value(
                    self._task(totp_verification_url="https://example.com/webhook"),
                    allowed_credential_parameter_keys=[],
                )
                unscoped = await resolve_otp_value(self._task())
        assert with_webhook is polled
        assert unscoped is not None
        assert not [r for r in logs if r["event"] == otp_service.SCOPE_SUPPRESSED_LEGACY_CREDENTIAL_EVENT]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["webhook", "email", "db"])
async def test_retry_poll_rejects_old_hash_until_fresh_candidate(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    rejected = OTPValue(value="650294", type=OTPType.TOTP)
    fresh = OTPValue(value="483917", type=OTPType.TOTP)
    cutoff = datetime(2026, 1, 1)
    fetchers = {name: AsyncMock(return_value=None) for name in ("webhook", "email", "db")}
    fetchers[source].side_effect = [rejected, fresh]
    monkeypatch.setattr(otp_service, "_get_otp_value_from_url", fetchers["webhook"])
    monkeypatch.setattr(otp_service, "_get_otp_value_from_email", fetchers["email"])
    monkeypatch.setattr(otp_service, "_get_otp_value_from_db", fetchers["db"])
    monkeypatch.setattr(otp_service, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
    monkeypatch.setattr(
        otp_service.app.DATABASE.organizations, "get_webhook_signing_api_key", AsyncMock(return_value=_mock_org_token())
    )
    result = await poll_otp_value(
        organization_id="org-test",
        totp_identifier="test@example.test",
        totp_verification_url="https://example.test/otp",
        created_after=cutoff,
        rejected_code_hash=hashlib.sha256(rejected.value.encode()).hexdigest(),
    )
    assert result == fresh
    assert fetchers["webhook"].await_args is not None
    for name in ("email", "db"):
        for args in fetchers[name].await_args_list:
            assert args.kwargs["created_after"] == cutoff


@pytest.mark.asyncio
async def test_retry_resolution_forwards_cutoff_and_ignores_inline_rejected_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejected = "650294"
    cutoff = datetime(2026, 1, 1)
    task = SimpleNamespace(
        task_id="task-test",
        otp_request_id=None,
        url="https://example.test/login",
        organization_id="org-test",
        workflow_run_id=None,
        navigation_payload={"otp": rejected},
        totp_identifier="test@example.test",
        totp_verification_url=None,
    )
    fresh = OTPValue(value="483917", type=OTPType.TOTP)
    poll = AsyncMock(return_value=fresh)
    monkeypatch.setattr(otp_service, "poll_otp_value", poll)
    monkeypatch.setattr(otp_service, "try_generate_totp_from_credential", lambda *args: None)
    rejected_hash = hashlib.sha256(rejected.encode()).hexdigest()
    result = await resolve_otp_value(
        task, expected_otp_type=OTPType.TOTP, created_after=cutoff, rejected_code_hash=rejected_hash
    )
    assert result == fresh
    assert poll.await_args.kwargs["created_after"] == cutoff
    assert poll.await_args.kwargs["rejected_code_hash"] == rejected_hash
    assert poll.await_args.kwargs["max_wait_seconds"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [False, True])
async def test_retry_db_skips_rejected_candidates_in_same_batch(monkeypatch: pytest.MonkeyPatch, raw: bool) -> None:
    cutoff = datetime(2026, 7, 30, 11)
    fresh_row = _parsed_otp_row(totp_code_id="fresh", content="", code="483917", otp_type=OTPType.TOTP)
    rejected_row = _parsed_otp_row(
        totp_code_id="rejected",
        content="",
        code="650294",
        otp_type=OTPType.TOTP,
        created_at=fresh_row.created_at + timedelta(seconds=1),
    )
    monkeypatch.setattr(
        otp_service.app.DATABASE.otp,
        "get_otp_codes",
        AsyncMock(
            return_value=[fresh_row] if raw else [rejected_row, fresh_row],
        ),
    )
    monkeypatch.setattr(
        otp_service.app.DATABASE.otp,
        "get_raw_otp_codes",
        AsyncMock(
            return_value=[_raw_otp_row(created_at=rejected_row.created_at)] if raw else [],
        ),
    )
    monkeypatch.setattr(
        otp_service, "parse_otp_login", AsyncMock(return_value=OTPValue(value="650294", type=OTPType.TOTP))
    )
    result = await _get_otp_value_from_db(
        "org-test",
        "otp@example.test",
        expected_otp_type=OTPType.TOTP,
        created_after=cutoff,
        rejected_code_hash=hashlib.sha256(b"650294").hexdigest(),
    )
    assert result is not None and result.value == fresh_row.code
    assert otp_service.app.DATABASE.otp.get_otp_codes.await_args.kwargs["created_after"] == cutoff


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["webhook", "email", "db"])
@pytest.mark.parametrize(
    ("supplied", "accepted"), [("AB-12C", "483917"), ("１２３４５６", "123456"), ("ABé12C", "483917")]
)
async def test_multi_box_poll_normalizes_or_skips_unsupported_codes(
    monkeypatch: pytest.MonkeyPatch, source: str, supplied: str, accepted: str
) -> None:
    fetchers = {key: AsyncMock(return_value=None) for key in ("webhook", "email", "db")}
    fetchers[source].side_effect = [
        OTPValue(value=supplied, type=OTPType.TOTP),
        OTPValue(value="483917", type=OTPType.TOTP),
    ]
    monkeypatch.setattr(otp_service, "_get_otp_value_from_url", fetchers["webhook"])
    monkeypatch.setattr(otp_service, "_get_otp_value_from_email", fetchers["email"])
    monkeypatch.setattr(otp_service, "_get_otp_value_from_db", fetchers["db"])
    monkeypatch.setattr(otp_service, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
    monkeypatch.setattr(
        otp_service.app.DATABASE.organizations, "get_webhook_signing_api_key", AsyncMock(return_value=_mock_org_token())
    )
    context = skyvern_context.SkyvernContext(task_id="task-format")
    with skyvern_context.scoped(context), structlog.testing.capture_logs() as logs:
        result = await poll_otp_value(
            organization_id="org-test",
            totp_identifier="test@example.test",
            totp_verification_url="https://example.test/otp",
            expected_otp_type=OTPType.TOTP,
            multi_field_expected_digits=6,
        )
    assert result is not None and result.value == accepted
    if supplied != "１２３４５６":
        assert any(entry.get("reason") == "unsupported_code_format" for entry in logs)
    assert supplied not in str(logs)
    assert supplied in context.runtime_secret_values
    assert supplied in context.multi_field_totp_mask_values["task-format"]


@pytest.mark.asyncio
async def test_rejected_raw_otp_is_parsed_once_across_poll_iterations(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _raw_otp_row()
    context = otp_service.RawOTPVerificationContext()
    parser = AsyncMock(return_value=OTPValue(value="ABC DEF", type=OTPType.TOTP))
    monkeypatch.setattr(otp_service, "parse_otp_login", parser)
    monkeypatch.setattr(otp_service.app.DATABASE.otp, "get_otp_codes", AsyncMock(return_value=[]))
    monkeypatch.setattr(otp_service.app.DATABASE.otp, "get_raw_otp_codes", AsyncMock(return_value=[row]))
    promote = AsyncMock()
    monkeypatch.setattr(otp_service.app.DATABASE.otp, "promote_raw_otp_code", promote)
    for _ in range(2):
        assert (
            await _get_otp_value_from_db(
                "org-test",
                "otp@example.test",
                expected_otp_type=OTPType.TOTP,
                raw_context=context,
                rejected_code_hash=hashlib.sha256(b"ABCDEF").hexdigest(),
                multi_field_expected_digits=6,
            )
            is None
        )
    assert parser.await_count == 1
    assert not promote.await_args_list
