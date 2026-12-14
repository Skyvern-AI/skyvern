from __future__ import annotations

from typing import Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from skyvern.config import CodeBlockMode, settings
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.ember.config import (
    AGENT_BLOCKS_ONLY,
    ALL_BLOCK_FAMILIES,
    CODE_BLOCKS_ONLY,
    EmberConfig,
    authoring_capability_for_request,
)
from skyvern.forge.sdk.routes import ember as ember_route
from skyvern.forge.sdk.routes.ember import (
    EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON,
    _build_recoverable_route_agent_result,
    _capture_ember_code_mode_opt_out,
    _effective_ember_build_mode,
    _reason_category_for_ember_code_mode_opt_out,
)
from skyvern.forge.sdk.schemas.ember import EmberChatRequest
from skyvern.forge.sdk.schemas.ember_turn_outcome import ConnectedAccountChoice, ResponseKind, TurnOutcome


def _request(mode: Literal["build"] | None, code_block: bool | None) -> EmberChatRequest:
    return EmberChatRequest(
        workflow_permanent_id="wpid-1",
        workflow_id="wf-1",
        workflow_copilot_chat_id="chat-1",
        message="message",
        workflow_yaml="title: Example",
        mode=mode,
        code_block=code_block,
    )


def _outcome(
    *,
    mode: str | None,
    code_available: bool = True,
    last_code_build_failed: bool = False,
    pending_capability: str | None = None,
    turn_id: str | None = "prior-turn",
) -> TurnOutcome:
    return TurnOutcome(
        response_kind=ResponseKind.BUILD,
        copilot_effective_mode=mode,
        copilot_code_available=code_available,
        copilot_last_code_build_failed=last_code_build_failed,
        copilot_pending_capability=pending_capability,
        copilot_turn_id=turn_id,
    )


@pytest.mark.parametrize(
    ("mode", "code_block", "code_mode_fallback", "expected"),
    [
        ("build", None, True, "code"),
        ("build", False, True, "build"),
        ("build", True, False, "code"),
        (None, True, False, "code"),
        (None, False, True, "build"),
        (None, None, False, None),
        (None, None, True, "code"),
    ],
)
def test_effective_ember_build_mode(
    mode: str | None, code_block: bool | None, code_mode_fallback: bool, expected: str
) -> None:
    assert (
        _effective_ember_build_mode(
            _request(mode, code_block),
            code_mode_fallback=code_mode_fallback,
        )
        == expected
    )


def test_chat_request_rejects_removed_ask_mode() -> None:
    with pytest.raises(ValidationError):
        EmberChatRequest.model_validate(
            {
                "workflow_permanent_id": "wpid-1",
                "workflow_id": "wf-1",
                "workflow_copilot_chat_id": "chat-1",
                "message": "message",
                "workflow_yaml": "title: Example",
                "mode": "ask",
            }
        )


@pytest.mark.parametrize(
    ("prior", "expected"),
    [
        (_outcome(mode="code", last_code_build_failed=True, pending_capability="capability"), "failure"),
        (_outcome(mode="code", last_code_build_failed=True, pending_capability="capability"), "failure"),
        (
            TurnOutcome(
                response_kind=ResponseKind.RECOVER,
                copilot_effective_mode="code",
                terminal_reason=EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON,
                copilot_pending_capability="capability",
            ),
            "failure",
        ),
        (_outcome(mode="code", pending_capability="capability"), "missing_capability"),
        (_outcome(mode="code"), "confusion"),
    ],
)
def test_reason_category_for_ember_code_mode_opt_out(prior: TurnOutcome, expected: str) -> None:
    assert _reason_category_for_ember_code_mode_opt_out(prior) == expected


def test_capture_ember_code_mode_opt_out_uses_chat_id_as_distinct_id(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = MagicMock()
    monkeypatch.setattr(ember_route.analytics, "capture", capture)

    prior = _outcome(
        mode="code",
        last_code_build_failed=True,
        pending_capability="credential-typed code synthesis",
        turn_id="turn-prior",
    )

    _capture_ember_code_mode_opt_out(
        prior_turn_outcome=prior,
        to_mode="build",
        workflow_copilot_chat_id="chat-123",
        workflow_permanent_id="wpid-123",
        organization_id="org-123",
        turn_id="turn-current",
    )

    capture.assert_called_once_with(
        "copilot_code_mode_opt_out",
        data={
            "from_mode": "code",
            "to_mode": "build",
            "reason_category": "failure",
            "last_code_build_failed": True,
            "pending_capability": "credential-typed code synthesis",
            "org_id": "org-123",
            "workflow_permanent_id": "wpid-123",
            "workflow_copilot_chat_id": "chat-123",
            "turn_id": "turn-current",
            "prior_turn_id": "turn-prior",
        },
        distinct_id="chat-123",
    )


def test_capture_ember_code_mode_opt_out_skips_non_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = MagicMock()
    monkeypatch.setattr(ember_route.analytics, "capture", capture)

    _capture_ember_code_mode_opt_out(
        prior_turn_outcome=_outcome(mode="build", code_available=False),
        to_mode="build",
        workflow_copilot_chat_id="chat-123",
        workflow_permanent_id="wpid-123",
        organization_id="org-123",
        turn_id="turn-current",
    )

    capture.assert_not_called()


def test_build_recoverable_route_agent_result_sets_failure_turn_outcome() -> None:
    choices = [
        ConnectedAccountChoice(
            connection_id="goac_1",
            name="Google Sheets",
            state="active",
            email_address="first@example.test",
        )
    ]
    agent_result, failure = _build_recoverable_route_agent_result(
        RuntimeError("boom"),
        workflow_modified=False,
        clear_proposed_workflow=False,
        global_llm_context=None,
        turn_id="turn-error",
        turn_index=2,
        prior_turn_outcome=TurnOutcome(
            response_kind=ResponseKind.CLARIFY,
            connected_account_choices=choices,
        ),
    )

    assert agent_result.turn_outcome is not None
    assert agent_result.turn_outcome.response_kind is ResponseKind.RECOVER
    assert agent_result.turn_outcome.reason_code == failure.failure_kind
    assert agent_result.turn_outcome.terminal_reason == EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON
    assert agent_result.turn_outcome.connected_account_choices == choices
    assert agent_result.narrative_payload is not None
    assert agent_result.narrative_payload["connectedAccountChoices"] == [
        choice.model_dump(mode="json") for choice in choices
    ]
    assert _reason_category_for_ember_code_mode_opt_out(agent_result.turn_outcome) == "failure"


def test_ember_config_defaults_to_agent_blocks_only() -> None:
    assert EmberConfig().authoring_capability == AGENT_BLOCKS_ONLY


@pytest.mark.parametrize(
    ("code_block_mode", "has_code_block_access", "expected"),
    [
        (None, True, ALL_BLOCK_FAMILIES),
        (True, True, CODE_BLOCKS_ONLY),
        (False, True, AGENT_BLOCKS_ONLY),
        (None, False, AGENT_BLOCKS_ONLY),
        (True, False, AGENT_BLOCKS_ONLY),
        (False, False, AGENT_BLOCKS_ONLY),
    ],
)
def test_authoring_capability_for_request(
    code_block_mode: bool | None,
    has_code_block_access: bool,
    expected: object,
) -> None:
    assert authoring_capability_for_request(code_block_mode, has_code_block_access) == expected


def test_base_agent_function_default_config_authors_agent_blocks_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EMBER_CODE_BLOCK_MODE", True)

    config = AgentFunction().get_ember_config()

    assert config is not None
    assert config.authoring_capability == AGENT_BLOCKS_ONLY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code_block_mode", "has_code_block_access", "expected_capability", "expected_effective_code_mode"),
    [
        (None, True, ALL_BLOCK_FAMILIES, False),
        (True, True, CODE_BLOCKS_ONLY, True),
        (False, True, AGENT_BLOCKS_ONLY, False),
        (None, False, AGENT_BLOCKS_ONLY, False),
        (True, False, AGENT_BLOCKS_ONLY, False),
    ],
)
async def test_request_config_resolver_matrix(
    monkeypatch: pytest.MonkeyPatch,
    code_block_mode: bool | None,
    has_code_block_access: bool,
    expected_capability: object,
    expected_effective_code_mode: bool,
) -> None:
    # The rows read the request against an org's access, so the dial is held on; that it drops an
    # unstated mode to agent blocks when off is the rollback, covered by the code-block flag suite.
    monkeypatch.setattr(settings, "EMBER_CODE_BLOCK_MODE", True)
    agent_function = AgentFunction()
    monkeypatch.setattr(agent_function, "has_code_block_access", AsyncMock(return_value=has_code_block_access))

    config = await agent_function.get_ember_config_for_request("o_test", code_block_mode=code_block_mode)

    assert config is not None
    assert config.authoring_capability == expected_capability
    assert config.code_block_available is has_code_block_access
    assert config.effective_code_block_mode is expected_effective_code_mode


@pytest.mark.asyncio
async def test_request_config_authors_agent_blocks_only_when_access_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = AgentFunction()
    monkeypatch.setattr(agent_function, "has_code_block_access", AsyncMock(side_effect=RuntimeError("boom")))

    config = await agent_function.get_ember_config_for_request("o_test")

    assert config is not None
    assert config.authoring_capability == AGENT_BLOCKS_ONLY


@pytest.mark.asyncio
async def test_base_agent_function_request_config_honors_code_block_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMBER_CODE_BLOCK_MODE", True)
    monkeypatch.setattr(settings, "CODE_BLOCK_MODE", CodeBlockMode.disabled)

    config = await AgentFunction().get_ember_config_for_request("o_test", code_block_mode=True)

    assert config is not None
    assert config.authoring_capability == AGENT_BLOCKS_ONLY
