from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.exceptions import (
    CaptchaSolveError,
    ImaginarySecretValue,
    InvalidElementForTextInput,
    MissingElement,
    MultipleElementsFound,
    PhoneNumberInputBrowserInteractionFailed,
    PhoneNumberInputBrowserValidityMismatch,
    PhoneNumberInputMismatch,
)
from skyvern.forge.sdk.api.llm.exceptions import LLMProviderError
from skyvern.forge.sdk.models import StepStatus
from skyvern.forge.sdk.services.bitwarden import BitwardenConstants
from skyvern.webeye.actions.actions import (
    ActionType,
    InputOrSelectContext,
    InputTextAction,
    TelInputOutcome,
    TelInputStrategy,
)
from skyvern.webeye.actions.handler import (
    ActionHandler,
    _fill_secret_with_readback,
    handle_input_text_action_direct,
)
from skyvern.webeye.actions.responses import ActionFailure, ActionSuccess
from tests.unit.conftest import make_input_element_mock
from tests.unit.helpers import make_organization, make_step, make_task

_NOW = datetime.now(UTC)
_ORG = make_organization(_NOW)
_TASK = make_task(_NOW, _ORG, navigation_payload={}, navigation_goal="Fill checkout contact fields")
_STEP = make_step(_NOW, _TASK, step_id="stp-tel-card-routing", status=StepStatus.created, order=0, output=None)


def _mock_input(attrs: dict[str, str | None]) -> MagicMock:
    el = make_input_element_mock(attrs=attrs)
    el.is_raw_input = AsyncMock(return_value=True)
    return el


async def _run_input_text(
    el: MagicMock,
    text: str,
    *,
    resolved: str | None = None,
    tel_fix_enabled: bool = True,
    tel_verify_side_effect: list[Exception | int] | None = None,
    tag_name: str = "input",
    blocker: MagicMock | None = None,
    input_or_select_context: InputOrSelectContext | None = None,
    current_value: str = "",
    wrap_secret_readback: bool = False,
) -> tuple[list, AsyncMock, AsyncMock, AsyncMock, MagicMock, AsyncMock]:
    # Production always parses a real InputOrSelectContext (the parse never returns None), so default to an
    # ordinary all-unset context here -- a None default would exercise a branch that cannot occur in prod.
    resolved_context = input_or_select_context if input_or_select_context is not None else InputOrSelectContext()
    dom_instance = MagicMock()
    dom_instance.get_skyvern_element_by_id = AsyncMock(return_value=el)
    if blocker is not None:
        # find_blocking_element() retargets the fill from `el` to this editable blocker.
        el.find_blocking_element = AsyncMock(return_value=(blocker, True))

    inc = MagicMock()
    inc.start_listen_dom_increment = AsyncMock()
    inc.stop_listen_dom_increment = AsyncMock()
    inc.get_incremental_element_tree = AsyncMock(return_value=[])

    skyvern_frame = MagicMock()
    skyvern_frame.safe_wait_for_animation_end = AsyncMock()

    scraped_page = MagicMock()
    scraped_page.id_to_element_dict = {"AADC": {"tagName": tag_name}}

    card_readback = AsyncMock(return_value=None)
    tel_verify = (
        AsyncMock(return_value=10) if tel_verify_side_effect is None else AsyncMock(side_effect=tel_verify_side_effect)
    )
    phone_format = AsyncMock(return_value=text)
    warning_log = MagicMock()
    secret_readback = (
        AsyncMock(wraps=_fill_secret_with_readback) if wrap_secret_readback else AsyncMock(return_value=None)
    )
    # A resolved secret differs from the action's placeholder text; when equal, the value is not a secret.
    secret_return = text if resolved is None else resolved

    with (
        patch("skyvern.webeye.actions.handler.DomUtil", return_value=dom_instance),
        patch("skyvern.webeye.actions.handler.SkyvernFrame.create_instance", new=AsyncMock(return_value=skyvern_frame)),
        patch("skyvern.webeye.actions.handler.IncrementalScrapePage", return_value=inc),
        patch("skyvern.webeye.actions.handler.get_input_value", new=AsyncMock(return_value=current_value)),
        patch(
            "skyvern.webeye.actions.handler.get_actual_value_of_parameter_if_secret_with_task",
            return_value=secret_return,
        ),
        patch(
            "skyvern.webeye.actions.handler._get_input_or_select_context",
            new=AsyncMock(return_value=resolved_context),
        ),
        patch("skyvern.webeye.actions.handler._is_tel_digit_fix_enabled", new=AsyncMock(return_value=tel_fix_enabled)),
        patch("skyvern.webeye.actions.handler.check_phone_number_format", new=phone_format),
        patch("skyvern.webeye.actions.handler._fill_card_number_with_readback", new=card_readback),
        patch("skyvern.webeye.actions.handler._fill_secret_with_readback", new=secret_readback),
        patch("skyvern.webeye.actions.handler._verify_tel_input_after_fill", new=tel_verify),
        patch("skyvern.webeye.actions.handler.LOG.warning", new=warning_log),
    ):
        results = await handle_input_text_action_direct(
            action=InputTextAction(element_id="AADC", text=text, reasoning="fill field"),
            page=MagicMock(),
            scraped_page=scraped_page,
            task=_TASK,
            step=_STEP,
        )

    return results, card_readback, tel_verify, phone_format, warning_log, secret_readback


@pytest.mark.asyncio
async def test_action_handler_logs_tel_outcome_once_without_phone_value() -> None:
    synthetic_phone = "2245550199"
    action = InputTextAction(element_id="AADC", text=synthetic_phone, reasoning="fill phone")
    outcome = TelInputOutcome(
        flag_enabled=True,
        final_element_id="AADC",
        strategy=TelInputStrategy.sequential_national,
        expected_digit_count=10,
        actual_digit_count=10,
        browser_valid=True,
        attempt_count=1,
        retargeted=False,
    )

    async def patched_input_handler(action: InputTextAction, **_kwargs: object) -> list[ActionSuccess]:
        action.tel_input_outcome = outcome
        return [ActionSuccess()]

    with (
        patch("skyvern.webeye.actions.handler._handle_input_text_action", new=patched_input_handler),
        patch("skyvern.webeye.actions.handler.LOG.info") as log_info,
    ):
        results = await handle_input_text_action_direct(
            action=action,
            page=MagicMock(),
            scraped_page=MagicMock(),
            task=_TASK,
            step=_STEP,
        )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    assert action.tel_input_outcome is None
    terminal_logs = [call for call in log_info.call_args_list if call.args and call.args[0] == "tel_input_outcome"]
    assert len(terminal_logs) == 1
    terminal_kwargs = terminal_logs[0].kwargs
    assert terminal_kwargs["sampling"] is False
    assert terminal_kwargs["terminal_result"] == "completed"
    assert terminal_kwargs["exception_type"] is None
    assert synthetic_phone not in str(terminal_kwargs)


@pytest.mark.asyncio
async def test_dispatcher_tel_outcome_emission_failure_preserves_success() -> None:
    action = InputTextAction(element_id="AADC", text="224-555-0199", reasoning="fill phone")
    outcome = TelInputOutcome(
        flag_enabled=True,
        final_element_id="AADC",
        strategy=TelInputStrategy.sequential_national,
        expected_digit_count=10,
        actual_digit_count=10,
        browser_valid=True,
        attempt_count=1,
        retargeted=False,
    )
    decided_result = ActionSuccess()

    async def successful_input_handler(action: InputTextAction, *_args: object) -> list[ActionSuccess]:
        action.tel_input_outcome = outcome
        return [decided_result]

    def fail_terminal_log(event: object, *_args: object, **_kwargs: object) -> None:
        if event == "tel_input_outcome":
            raise RuntimeError("synthetic telemetry failure")

    app_mock = MagicMock()
    app_mock.AGENT_FUNCTION.wait_for_challenge_solver = AsyncMock(return_value=None)
    with (
        patch("skyvern.webeye.actions.handler.app", app_mock),
        patch("skyvern.webeye.actions.handler.check_for_invalid_web_action", return_value=None),
        patch.dict(ActionHandler._handled_action_types, {ActionType.INPUT_TEXT: successful_input_handler}, clear=True),
        patch.dict(ActionHandler._setup_action_types, {}, clear=True),
        patch.dict(ActionHandler._teardown_action_types, {}, clear=True),
        patch("skyvern.webeye.actions.handler.LLMCallerManager.get_llm_caller", return_value=None),
        patch("skyvern.webeye.actions.handler.LOG.info", side_effect=fail_terminal_log),
    ):
        results = await ActionHandler._handle_action(
            scraped_page=MagicMock(),
            task=_TASK,
            step=_STEP,
            page=MagicMock(),
            action=action,
        )

    assert len(results) == 1
    assert results[0] is decided_result
    assert action.status.value == "completed"
    assert action.tel_input_outcome is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["log_info", "model_dump"])
async def test_direct_tel_outcome_emission_fails_open(failure_mode: str) -> None:
    action = InputTextAction(element_id="AADC", text="224-555-0199", reasoning="fill phone")
    outcome = TelInputOutcome(
        flag_enabled=True,
        final_element_id="AADC",
        strategy=TelInputStrategy.sequential_national,
        expected_digit_count=10,
        actual_digit_count=10,
        browser_valid=True,
        attempt_count=1,
        retargeted=False,
    )
    decided_result = ActionSuccess()
    original_exception = RuntimeError("synthetic direct failure")

    if failure_mode == "log_info":

        async def patched_input_handler(action: InputTextAction, **_kwargs: object) -> list[ActionSuccess]:
            action.tel_input_outcome = outcome
            return [decided_result]

        def fail_terminal_log(event: object, *_args: object, **_kwargs: object) -> None:
            if event == "tel_input_outcome":
                raise RuntimeError("synthetic telemetry failure")

        with (
            patch("skyvern.webeye.actions.handler._handle_input_text_action", new=patched_input_handler),
            patch("skyvern.webeye.actions.handler.LOG.info", side_effect=fail_terminal_log),
        ):
            results = await handle_input_text_action_direct(
                action=action,
                page=MagicMock(),
                scraped_page=MagicMock(),
                task=_TASK,
                step=_STEP,
            )

        assert len(results) == 1
        assert results[0] is decided_result
    else:
        serialized_outcome = MagicMock()
        serialized_outcome.model_dump.side_effect = RuntimeError("synthetic serialization failure")

        async def patched_input_handler(action: InputTextAction, **_kwargs: object) -> list[ActionSuccess]:
            action.tel_input_outcome = serialized_outcome
            raise original_exception

        with patch("skyvern.webeye.actions.handler._handle_input_text_action", new=patched_input_handler):
            with pytest.raises(RuntimeError) as raised:
                await handle_input_text_action_direct(
                    action=action,
                    page=MagicMock(),
                    scraped_page=MagicMock(),
                    task=_TASK,
                    step=_STEP,
                )

        assert raised.value is original_exception

    assert action.tel_input_outcome is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_error",
    [
        pytest.param(MissingElement(element_id="synthetic"), id="missing-element"),
        pytest.param(MultipleElementsFound(2, element_id="synthetic"), id="multiple-elements"),
        pytest.param(LLMProviderError("synthetic-provider"), id="llm-provider"),
        pytest.param(ImaginarySecretValue("synthetic-secret"), id="imaginary-secret"),
        pytest.param(CaptchaSolveError(), id="captcha-solve"),
        pytest.param(asyncio.TimeoutError("synthetic-timeout"), id="asyncio-timeout"),
        pytest.param(RuntimeError("synthetic-browser-error"), id="generic"),
    ],
)
async def test_phone_final_catch_preserves_typed_errors_and_wraps_generic(final_error: Exception) -> None:
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})
    el.is_auto_completion_input = AsyncMock(side_effect=final_error)

    if type(final_error) is RuntimeError:
        results, *_ = await _run_input_text(el, "224-555-0199")
        assert len(results) == 1 and isinstance(results[0], ActionFailure)
        assert results[0].exception_type == PhoneNumberInputBrowserInteractionFailed.__name__
    else:
        with pytest.raises(type(final_error)) as raised:
            await _run_input_text(el, "224-555-0199")
        assert raised.value is final_error


@pytest.mark.asyncio
async def test_already_filled_invalid_treatment_tel_fails_closed() -> None:
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})
    with patch("skyvern.webeye.actions.handler._probe_tel_browser_validity", new=AsyncMock(return_value=False)):
        results, _, _, _, _, _ = await _run_input_text(
            el,
            "224-555-0199",
            current_value="224-555-0199",
        )

    assert len(results) == 1 and isinstance(results[0], ActionFailure)
    assert results[0].exception_type == PhoneNumberInputBrowserValidityMismatch.__name__


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "tel_fix_enabled"),
    [
        ("+44 20 7946 0958", True),
        ("224-555-0199", False),
    ],
)
async def test_already_filled_invalid_ineligible_or_control_tel_preserves_success(
    text: str,
    tel_fix_enabled: bool,
) -> None:
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})
    with patch("skyvern.webeye.actions.handler._probe_tel_browser_validity", new=AsyncMock(return_value=False)):
        results, _, _, _, _, _ = await _run_input_text(
            el,
            text,
            current_value=text,
            tel_fix_enabled=tel_fix_enabled,
        )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)


@pytest.mark.asyncio
async def test_tel_flag_off_preserves_legacy_format_and_sequential_fill() -> None:
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})

    results, _, tel_verify, phone_format, _, _ = await _run_input_text(
        el,
        "224-555-0199",
        tel_fix_enabled=False,
    )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    phone_format.assert_awaited_once()
    el.input_sequentially.assert_awaited_once_with(text="224-555-0199")
    tel_verify.assert_not_awaited()
    el.input_clear.assert_not_awaited()
    el.input_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_separator_only_tel_never_forces_nanp_country_code() -> None:
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})
    mismatches = [
        PhoneNumberInputMismatch(expected_digit_count=10, actual_digit_count=12),
        PhoneNumberInputMismatch(expected_digit_count=10, actual_digit_count=12),
    ]

    results, _, tel_verify, _, warning_log, _ = await _run_input_text(
        el,
        "224-555-0199",
        tel_verify_side_effect=mismatches,
    )

    assert len(results) == 1 and isinstance(results[0], ActionFailure)
    assert tel_verify.await_count == 2
    assert all(call.kwargs["allow_nanp_country_prefix"] is False for call in tel_verify.await_args_list)
    el.input_clear.assert_awaited_once()
    el.input_fill.assert_awaited_once_with(text="2245550199")
    warning_log.assert_called_once_with(
        "Phone input read-back mismatch after retry",
        element_id="AADC",
        expected_digit_count=10,
        actual_digit_count=12,
    )


@pytest.mark.asyncio
async def test_secret_readback_runs_on_retargeted_element_type() -> None:
    # The read-back gate reads the live type of the actual (blocker) element: retargeting an in-scope text
    # element to a password blocker still runs the read-back, keyed on the blocker's type.
    el = _mock_input({"type": "text", "autocomplete": None, "name": "overlay"})
    blocker = _mock_input({"type": "password", "autocomplete": None, "name": "password"})

    results, card_readback, tel_verify, phone_format, _, secret_readback = await _run_input_text(
        el, "{{ sec }}", resolved="mysecretvalue", tag_name="input", blocker=blocker
    )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    secret_readback.assert_awaited_once_with(
        skyvern_element=blocker,
        tag_name="input",
        text="mysecretvalue",
        input_type="password",
        maxlength=None,
        engine_selection=None,
        sequential_first=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "readback,succeeds",
    [
        ("123 456", True),  # the field groups the code for display
        ("123-456", True),
        ("654 321", False),  # reordered digits still fail closed
        ("12 345", False),  # truncated code still fails closed
        ("123a456", False),  # a non-separator character is not display grouping
    ],
)
async def test_single_field_totp_readback_accepts_display_grouping(readback: str, succeeds: bool) -> None:
    el = _mock_input({"type": "text", "autocomplete": None, "name": "verification-code"})

    with (
        patch("skyvern.webeye.actions.handler.get_totp_secret_with_task", return_value="seed"),
        patch("skyvern.webeye.actions.handler.generate_totp_value_from_secret", return_value="123456"),
    ):
        results, _, _, _, _, _ = await _run_input_text(
            el,
            "{{ totp }}",
            resolved=str(BitwardenConstants.TOTP),
            current_value=readback,
            wrap_secret_readback=True,
        )

    assert len(results) == 1
    assert results[0].success is succeeds
    if succeeds:
        el.input_sequentially.assert_not_awaited()
    else:
        assert results[0].exception_type == "SecretInputMismatch"


@pytest.mark.asyncio
async def test_residual_sequential_path_runs_truncation_heal() -> None:
    # SKY-13631 coverage preserved after the fill-first flip: a path still typed character-by-character (here a
    # tel field with the digit fix off) runs the observational truncation heal right after input_sequentially.
    el = _mock_input({"type": "tel", "autocomplete": None, "name": "phone"})

    with patch("skyvern.webeye.actions.handler._heal_truncated_freetext_input", new=AsyncMock()) as heal:
        results, *_ = await _run_input_text(el, "224-555-0199", tel_fix_enabled=False)

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    el.input_sequentially.assert_awaited_once_with(text="224-555-0199")
    heal.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_element_for_text_input_is_not_swallowed_into_success() -> None:
    # If the live node disagrees with the scraped tag, input_fill raises InvalidElementForTextInput -- a
    # SkyvernException, not a PlaywrightError -- so the broad incremental handler falls to its swallow arm and
    # returns ActionSuccess with the credential never written. It must fail closed, matching the explicit
    # re-raise already added for SkyvernPageAnalysisTimeout (SKY-13821).
    el = _mock_input({"type": "text", "autocomplete": None, "name": "field"})
    el.input_fill = AsyncMock(side_effect=InvalidElementForTextInput(element_id="AADC", tag_name="input"))

    with pytest.raises(InvalidElementForTextInput):
        await _run_input_text(el, "some value")


@pytest.mark.asyncio
@pytest.mark.parametrize("typed_widget_attrs", [{"role": "combobox"}, {"aria-autocomplete": "inline"}])
async def test_secret_valued_typed_widget_keeps_keyboard_path_with_readback(
    typed_widget_attrs: dict[str, str],
) -> None:
    el = _mock_input({"type": "text", "name": "title", **typed_widget_attrs})

    results, card_readback, tel_verify, phone_format, _, secret_readback = await _run_input_text(
        el, "{{ sec }}", resolved="mysecretvalue"
    )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    secret_readback.assert_awaited_once_with(
        skyvern_element=el,
        tag_name="input",
        text="mysecretvalue",
        input_type="text",
        maxlength=None,
        engine_selection=None,
        sequential_first=True,
    )


@pytest.mark.asyncio
async def test_secret_in_maxlength_short_input_uses_sequential_not_atomic_readback() -> None:
    # An ordinary secret whose value exceeds a positive maxlength (an auto-advancing split field, e.g. SSN /
    # account boxes) must type sequentially so the per-key focus advance carries the remaining characters to
    # the sibling boxes. The atomic read-back would leave only a truncated prefix in the first box and, since
    # the value cannot round-trip, report success without verification (SKY-13821).
    el = _mock_input({"type": "text", "maxlength": "4", "name": "ssn"})

    results, card_readback, tel_verify, phone_format, warning_log, secret_readback = await _run_input_text(
        el, "{{ sec }}", resolved="123456789"
    )

    assert len(results) == 1 and isinstance(results[0], ActionSuccess)
    el.input_sequentially.assert_awaited_once_with(text="123456789")
    secret_readback.assert_not_awaited()
    el.input_fill.assert_not_awaited()
    # no secret leakage: the resolved value never reaches the warning log
    assert all("123456789" not in str(call) for call in warning_log.call_args_list)
