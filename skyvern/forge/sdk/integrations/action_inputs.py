from collections.abc import Mapping
from typing import Any


def text_input(inputs: Mapping[str, Any], name: str) -> str:
    value = inputs.get(name)
    return value.strip() if isinstance(value, str) else ""
