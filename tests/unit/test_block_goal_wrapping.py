"""Tests for the block-goal wrap helper (SKY-9174, Part B).

Covers wrapping of ``navigation_goal``, ``complete_criterion``, and
``terminate_criterion`` via ``MINI_GOAL_TEMPLATE``.
"""

from __future__ import annotations

import pytest
import yaml

from skyvern.constants import MINI_GOAL_TEMPLATE
from skyvern.forge.sdk.routes.ember import _process_workflow_yaml
from skyvern.forge.sdk.workflow.block_goal_wrapping import wrap_block_goals, wrap_workflow_block_goals

pytestmark = pytest.mark.usefixtures("no_saved_workflow")

USER_MESSAGE = "Submit a contact form on example.com with my details."


def _yaml_with_blocks(*blocks: dict) -> str:
    return yaml.safe_dump(
        {
            "title": "test workflow",
            "workflow_definition": {"parameters": [], "blocks": list(blocks)},
        },
        sort_keys=False,
    )


def _blocks_from(yaml_str: str) -> list[dict]:
    return yaml.safe_load(yaml_str)["workflow_definition"]["blocks"]


def _wrapped(mini_goal: str) -> str:
    return MINI_GOAL_TEMPLATE.format(mini_goal=mini_goal, main_goal=USER_MESSAGE)


def test_wraps_terminate_criterion() -> None:
    src = _yaml_with_blocks(
        {
            "block_type": "validation",
            "label": "v",
            "complete_criterion": "order placed",
            "terminate_criterion": "payment failed",
        },
    )

    out = wrap_block_goals(src, USER_MESSAGE)

    block = _blocks_from(out)[0]
    assert block["complete_criterion"] == _wrapped("order placed")
    assert block["terminate_criterion"] == _wrapped("payment failed")


@pytest.mark.asyncio
async def test_wrap_workflow_block_goals_wraps_runtime_copy_only() -> None:
    workflow = await _process_workflow_yaml(
        settings_fallback_yaml="enable_self_healing: false",
        workflow_id="w_test",
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        workflow_yaml=_yaml_with_blocks(
            {
                "block_type": "navigation",
                "label": "submit",
                "navigation_goal": "Submit the contact form.",
                "complete_criterion": "The confirmation page is visible.",
            }
        ),
    )

    wrapped = wrap_workflow_block_goals(workflow, USER_MESSAGE)

    original_block = workflow.workflow_definition.blocks[0]
    wrapped_block = wrapped.workflow_definition.blocks[0]
    assert original_block.navigation_goal == "Submit the contact form."
    assert original_block.complete_criterion == "The confirmation page is visible."
    assert wrapped_block.navigation_goal == _wrapped("Submit the contact form.")
    assert wrapped_block.complete_criterion == _wrapped("The confirmation page is visible.")
    assert wrapped is not workflow


@pytest.mark.asyncio
async def test_wrap_workflow_block_goals_recurses_into_loop_blocks() -> None:
    workflow = await _process_workflow_yaml(
        settings_fallback_yaml="enable_self_healing: false",
        workflow_id="w_test",
        workflow_permanent_id="wpid_test",
        organization_id="o_test",
        workflow_yaml=yaml.safe_dump(
            {
                "title": "loop workflow",
                "workflow_definition": {
                    "parameters": [
                        {
                            "parameter_type": "workflow",
                            "key": "items",
                            "workflow_parameter_type": "json",
                            "default_value": '["alpha"]',
                        }
                    ],
                    "blocks": [
                        {
                            "block_type": "for_loop",
                            "label": "loop",
                            "loop_over_parameter_key": "items",
                            "loop_blocks": [
                                {
                                    "block_type": "navigation",
                                    "label": "inner_nav",
                                    "navigation_goal": "Process each item.",
                                },
                                {
                                    "block_type": "validation",
                                    "label": "inner_check",
                                    "complete_criterion": "The item is processed.",
                                },
                            ],
                        }
                    ],
                },
            },
            sort_keys=False,
        ),
    )

    wrapped = wrap_workflow_block_goals(workflow, USER_MESSAGE)

    original_loop_blocks = workflow.workflow_definition.blocks[0].loop_blocks
    wrapped_loop_blocks = wrapped.workflow_definition.blocks[0].loop_blocks
    assert original_loop_blocks[0].navigation_goal == "Process each item."
    assert original_loop_blocks[1].complete_criterion == "The item is processed."
    assert wrapped_loop_blocks[0].navigation_goal == _wrapped("Process each item.")
    assert wrapped_loop_blocks[1].complete_criterion == _wrapped("The item is processed.")
