from __future__ import annotations

from skyvern.forge.sdk.ember.turn_outcome import (
    build_minimal_turn_outcome,
    build_turn_outcome,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import ConnectedAccountChoice, ResponseKind, TurnOutcome


def test_build_turn_outcome_merges_inherited_and_extra() -> None:
    outcome = build_turn_outcome(
        "drafted v1",
        response_kind=ResponseKind.BUILD,
        tool_calls=["update_workflow", "run_blocks_and_collect_debug"],
        inherited_blocked_signatures=["aaaa"],
        extra_blocked_signatures=["bbbb"],
    )
    assert outcome.response_kind is ResponseKind.BUILD
    assert outcome.tool_calls == ["update_workflow", "run_blocks_and_collect_debug"]
    assert outcome.blocked_signatures == ["aaaa", "bbbb"]


def test_turn_outcome_json_round_trip() -> None:
    outcome = build_minimal_turn_outcome(
        "answer",
        response_kind=ResponseKind.CLARIFY,
        inherited_blocked_signatures=["xyz"],
    )
    payload = outcome.model_dump(mode="json")
    restored = TurnOutcome.model_validate(payload)
    assert restored == outcome


def test_turn_outcome_round_trips_connected_account_choices() -> None:
    outcome = TurnOutcome(
        response_kind=ResponseKind.CLARIFY,
        connected_account_choices=[ConnectedAccountChoice(connection_id="goac_1", name="Sheets", state="active")],
    )

    assert TurnOutcome.model_validate(outcome.model_dump(mode="json")) == outcome
