"""Sessionless proxy refusals belong to the browser, not the current workflow context."""

from __future__ import annotations

from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

# The reason on record for a refused website that the browser could not reach over United States (ISP) either.
REFUSED_OVER_ISP_TOO = "blocked_over_isp_too"

BROWSER_PROXY_REFUSALS: WeakKeyDictionary[BrowserContext, dict[str, tuple[float, int, str]]] = WeakKeyDictionary()
