from __future__ import annotations

from unittest.mock import MagicMock

from skyvern.webeye.browser_object_predicates import is_page_like


def test_page_like_rejects_object_carrying_frame_ownership_markers() -> None:
    # Even a duck object that exposes every page capability is rejected when it
    # also reports a parent page/frame -- that is a subframe, not a page.
    frame_shaped = MagicMock(spec=["main_frame", "context", "bring_to_front", "evaluate", "page", "parent_frame"])
    assert is_page_like(frame_shaped) is False
