"""An INTEGER workflow parameter must not silently truncate a fractional run input."""

import pytest

from skyvern.exceptions import InvalidWorkflowParameter
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameterType


@pytest.mark.parametrize("value", [3.9, True, -2.5])
def test_fractional_or_boolean_integer_run_input_is_rejected(value: object) -> None:
    with pytest.raises(InvalidWorkflowParameter):
        WorkflowParameterType.INTEGER.convert_value(value)


def test_integral_integer_run_input_is_still_accepted() -> None:
    assert WorkflowParameterType.INTEGER.convert_value(7) == 7
    assert WorkflowParameterType.INTEGER.convert_value("7") == 7
