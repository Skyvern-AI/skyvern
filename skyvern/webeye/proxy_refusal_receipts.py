"""Sessionless proxy refusals belong to the browser, not the current workflow context."""

from __future__ import annotations

from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

BROWSER_PROXY_REFUSALS: WeakKeyDictionary[BrowserContext, dict[str, tuple[float, int, str]]] = WeakKeyDictionary()
