from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

OUTSIDE_CANCEL_KEY = "outside_cancel"
_LIST_MAX_ITEMS = 12
_ITEM_MAX_CHARS = 180


class OutsideCancel(BaseModel):
    """The test run was canceled and this chat did not cancel it; which client did is not recorded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    canceled_at: datetime | None = None
    # Read after the poll saw the cancel, so a block listed here may have finished since.
    blocks_unfinished_when_read: list[str] = Field(default_factory=list)
    block_reasons: list[str] = Field(default_factory=list)

    @field_validator("blocks_unfinished_when_read", "block_reasons")
    @classmethod
    def _bounded_unique(cls, values: list[str]) -> list[str]:
        cleaned = (" ".join(value.split())[:_ITEM_MAX_CHARS] for value in values)
        return list(dict.fromkeys(value for value in cleaned if value))[:_LIST_MAX_ITEMS]


def outside_cancel_from_result(result: Mapping[str, object]) -> OutsideCancel | None:
    data = result.get("data")
    payload = data.get(OUTSIDE_CANCEL_KEY) if isinstance(data, Mapping) else None
    if not isinstance(payload, Mapping):
        return None
    try:
        return OutsideCancel.model_validate(payload)
    except ValidationError:
        return None


def outside_cancel_sentence(fact: OutsideCancel, *, include_block_reasons: bool = True) -> str:
    when = f" at {fact.canceled_at:%Y-%m-%d %H:%M:%S} UTC" if fact.canceled_at is not None else ""
    parts = [f"The test run was canceled{when}, and this chat did not cancel it"]
    if fact.blocks_unfinished_when_read:
        parts.append(f"blocks still unfinished when the result was read: {', '.join(fact.blocks_unfinished_when_read)}")
    if include_block_reasons and fact.block_reasons:
        parts.append(f"canceled blocks reported: {' | '.join(fact.block_reasons)}")
    return "; ".join(parts).rstrip(".") + "."
