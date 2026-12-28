from __future__ import annotations

from dataclasses import replace

from skyvern.forge.sdk.ember.result_evidence import (
    ScoutObservedBinding,
    mint_scout_observation_contract,
    scout_observation_bound_paths,
    scout_observation_contract_valid,
)


def _kv_relation(key_text: str, *, position: int = 0) -> dict[str, object]:
    return {
        "key_text": key_text,
        "container_selector": ".kv",
        "container_match_count": 7,
        "container_position": position,
        "value_child_index": 1,
        "direct_child_count": 2,
        "visible": True,
        "value_visible": True,
    }


def _kv_page_evidence(*, key_text: str = "Overall Credentialing Result") -> dict[str, object]:
    return {
        "current_url": "https://example.com/provider",
        "inspection_warnings": [],
        "result_containers_truncated": False,
        "key_value_relations_truncated": False,
        "key_value_relations": [_kv_relation(key_text)],
        "result_containers": [],
    }


def test_tampered_contract_is_rejected_by_validation_and_bound_paths() -> None:
    contract = mint_scout_observation_contract(
        _kv_page_evidence(),
        labels_by_path={"output.overall_credentialing_result": ("Overall Credentialing Result",)},
        url="https://example.com/provider",
        has_bounded_page_schema=True,
    )
    assert contract is not None

    forged_binding = ScoutObservedBinding(
        output_path="output.injected",
        kind="key_value",
        selector=".kv",
        selector_index=0,
        matched_label="Injected",
        value_witness="capture_nonempty_value",
    )
    tampered = replace(contract, bindings=contract.bindings + (forged_binding,))

    assert scout_observation_contract_valid(tampered) is False
    assert scout_observation_bound_paths(tampered) == set()
