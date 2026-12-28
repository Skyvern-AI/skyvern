"""``RealBrowserState.close`` runs registered on-close callbacks first.

Lets ``_start_frame_publisher`` register ``publisher.stop`` on the browser
state so any caller of ``close()`` stops the publisher implicitly.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from skyvern.webeye.real_browser_state import RealBrowserState


def _bare_state() -> RealBrowserState:
    """RealBrowserState with no live browser context; ``close`` should still
    invoke registered callbacks."""
    # ``pw`` is set to a no-op stub so ``close`` can short-circuit out of the
    # playwright stop branch without raising.
    pw_stub: Any = type("_PW", (), {"stop": AsyncMock()})()
    return RealBrowserState(pw=pw_stub, browser_context=None)


@pytest.mark.asyncio
async def test_close_swallows_callback_errors() -> None:
    """A misbehaving on-close callback must not block the rest of close."""
    state = _bare_state()
    later_ran = False

    async def cb_explodes() -> None:
        raise RuntimeError("boom")

    async def cb_later() -> None:
        nonlocal later_ran
        later_ran = True

    state.add_on_close(cb_explodes)
    state.add_on_close(cb_later)

    # Must not raise — close() is the universal teardown path.
    await state.close()
    assert later_ran is True
