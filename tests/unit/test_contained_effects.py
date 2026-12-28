import asyncio

import pytest

from skyvern.utils.contained_effects import contained_effect


def test_cancellation_still_propagates() -> None:
    """Containment covers failure, not teardown: swallowing cancellation would hang the caller."""

    async def cancelled_effect() -> None:
        with contained_effect("record something"):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled_effect())
