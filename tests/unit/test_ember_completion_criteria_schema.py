import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from skyvern.forge.sdk.db.models import EmberCompletionCriteriaSetModel
from skyvern.forge.sdk.db.repositories.workflow_parameters import WorkflowParametersRepository
from skyvern.forge.sdk.ember.completion_criteria_store import criteria_from_json
from skyvern.forge.sdk.schemas.ember import (
    EmberCompletionCriteriaSet,
    NonAdoptableCriteriaSet,
)
from tests.unit.conftest import MockAsyncSessionCtx, make_mock_session

_V1_ROW_FIXTURE = Path(__file__).parent / "fixtures" / "ember_completion_criteria_v1_row.json"
_V1_CRITERIA_PAYLOAD_MD5 = "8d79f38a1b6d136a0ecf7beaaa62f13f"


def _load_v1_row_data() -> dict[str, Any]:
    # The fixture is a stored row, keyed by physical column names rather than ORM attributes.
    data = json.loads(_V1_ROW_FIXTURE.read_text())
    data["ember_chat_id"] = data.pop("workflow_copilot_chat_id")
    return data


def _make_row(**overrides: Any) -> EmberCompletionCriteriaSetModel:
    data = _load_v1_row_data()
    data.update(overrides)
    return EmberCompletionCriteriaSetModel(**data)


async def _load_latest(
    row: EmberCompletionCriteriaSetModel,
) -> EmberCompletionCriteriaSet | NonAdoptableCriteriaSet | None:
    session = make_mock_session(row)
    repo = WorkflowParametersRepository(session_factory=lambda: MockAsyncSessionCtx(session))
    return await repo.get_latest_ember_completion_criteria_set(
        organization_id=row.organization_id,
        workflow_copilot_chat_id=row.ember_chat_id,
    )


def test_completion_criteria_set_keeps_list_storage_shape() -> None:
    now = datetime.now(UTC)
    criteria = [{"id": "c0", "outcome": "done", "pinability": "pinned"}]

    stored = EmberCompletionCriteriaSet.model_validate(
        {
            "completion_criteria_set_id": "wccs_1",
            "organization_id": "o_1",
            "workflow_copilot_chat_id": "wcc_1",
            "goal_epoch": 1,
            "status": "active",
            "criteria": criteria,
            "created_at": now,
            "modified_at": now,
        }
    )

    assert stored.criteria == criteria


def test_v1_fixture_criteria_payload_matches_custody_md5() -> None:
    data = _load_v1_row_data()
    payload_md5 = hashlib.md5(json.dumps(data["criteria"]).encode(), usedforsecurity=False).hexdigest()
    assert payload_md5 == _V1_CRITERIA_PAYLOAD_MD5


@pytest.mark.asyncio
async def test_loader_rejects_malformed_neutral_boolean_authority_projection() -> None:
    request_slot_id = "a" * 64
    criteria = [
        {
            "id": request_slot_id,
            "outcome": "The run reports whether public form exists.",
            "antecedent_family": "unconditional",
            "expected_output_shape": "goal_judgment_boolean",
            "requested_output_evidence_source": "independent_run_evidence",
            "kind": "outcome",
            "classification_output_key": "public_form_exists",
            "request_slot_id": request_slot_id,
            "pinability": "shapeless_valid",
            "mint_disposition": "decidable",
            "requested_output_floor_rekeyed": True,
            "floor_rekeyed_from_path": "output.login_only",
        }
    ]

    loaded = await _load_latest(_make_row(criteria=criteria))

    assert isinstance(loaded, NonAdoptableCriteriaSet)
    assert loaded.reason == "undecodable_v1_criteria"


@pytest.mark.asyncio
async def test_loader_admits_exact_legacy_floor_marked_neutral_boolean_tuple() -> None:
    request_slot_id = "a" * 64
    criteria = [
        {
            "id": request_slot_id,
            "outcome": "The run reports whether public form exists.",
            "antecedent_family": "unconditional",
            "expected_output_shape": "goal_judgment_boolean",
            "requested_output_evidence_source": "independent_run_evidence",
            "kind": "outcome",
            "classification_output_key": "public_form_exists",
            "request_slot_id": request_slot_id,
            "pinability": "shapeless_valid",
            "mint_disposition": "decidable",
            "requested_output_floor_rekeyed": True,
            "floor_rekeyed_from_path": "output.public_form_exists",
        }
    ]

    loaded = await _load_latest(_make_row(criteria=criteria))

    assert not isinstance(loaded, NonAdoptableCriteriaSet)
    (criterion,) = criteria_from_json(loaded.criteria)
    assert criterion.requested_output_floor_rekeyed is False
    assert criterion.floor_rekeyed_from_path is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "criteria_value",
    [
        {"contract_version": 2, "criteria": [{"id": "c0", "outcome": "done"}]},
        {"criteria": [{"id": "c0", "outcome": "done"}]},
        {"contract_version": 1, "criteria": "not-a-list"},
        {"contract_version": 1, "criteria": [{"id": "c1", "outcome": "done", "pinability": []}]},
        "not-json-criteria",
        7,
        [1, 2],
    ],
)
async def test_loader_returns_unknown_shape_disposition_without_raising(criteria_value: Any) -> None:
    loaded = await _load_latest(_make_row(criteria=criteria_value))

    assert isinstance(loaded, NonAdoptableCriteriaSet)
    assert loaded.reason == "unknown_shape"
    assert loaded.completion_criteria_set_id == "wccs_100000000000000001"
    assert loaded.goal_epoch == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inner",
    [
        [],
        [{}],
        [{"id": "c0", "outcome": "done"}, {"bogus": True}],
    ],
)
async def test_loader_rejects_v1_envelope_whose_criteria_do_not_fully_decode(inner: list[Any]) -> None:
    loaded = await _load_latest(_make_row(criteria={"contract_version": 1, "criteria": inner}))

    assert isinstance(loaded, NonAdoptableCriteriaSet)
    assert loaded.reason == "undecodable_v1_criteria"


@pytest.mark.asyncio
async def test_loader_absorbs_v1_scaffold_validation_failure_as_non_adoptable() -> None:
    loaded = await _load_latest(_make_row(created_at=None))

    assert isinstance(loaded, NonAdoptableCriteriaSet)
    assert loaded.reason == "unknown_shape"
