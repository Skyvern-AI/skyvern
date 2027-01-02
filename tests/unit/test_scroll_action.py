from unittest.mock import AsyncMock, Mock

import pytest

from skyvern.forge.sdk.event.factory import EventStrategyFactory
from skyvern.webeye.actions.actions import ScrollAction
from skyvern.webeye.actions.handler import handle_scroll_action
from skyvern.webeye.computer_surface import BrowserComputerSurface


@pytest.mark.asyncio
@pytest.mark.parametrize("use_surface", [False, True])
@pytest.mark.parametrize("x, y", [(0, 5), (5, 0), (0, 0), (None, 5), (5, None), (None, None)])
async def test_scroll_moves_cursor_only_for_complete_points(
    monkeypatch: pytest.MonkeyPatch, use_surface: bool, x: int | None, y: int | None
) -> None:
    page = Mock()
    surface = BrowserComputerSurface(page) if use_surface else None
    move_cursor = AsyncMock()
    scroll_by = AsyncMock()
    monkeypatch.setattr(EventStrategyFactory, "move_cursor", move_cursor)
    monkeypatch.setattr(EventStrategyFactory, "scroll_by", scroll_by)
    action = ScrollAction(x=x, y=y, scroll_x=0, scroll_y=80)

    await handle_scroll_action(action, page, Mock(), Mock(), Mock(), computer_surface=surface)

    if x is None or y is None:
        move_cursor.assert_not_awaited()
    else:
        move_cursor.assert_awaited_once_with(page, x, y)
    scroll_by.assert_awaited_once_with(page, 0, 80)
