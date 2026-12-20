import pytest

from skyvern.forge.sdk.fail_fast import shadow
from skyvern.forge.sdk.fail_fast.shadow import (
    _act_fp,
    _value_signature,
)
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import Action


@pytest.fixture(autouse=True)
def _clear_ledgers():
    shadow._LEDGERS.clear()
    yield
    shadow._LEDGERS.clear()


def test_value_signature_never_leaks_raw_value():
    secret = "123-45-6789"
    action = Action(action_type=ActionType.INPUT_TEXT, element_id="e1", text=secret)
    signature = _value_signature(action)
    assert secret not in signature
    assert len(signature) == 12
    assert secret not in _act_fp(action)
