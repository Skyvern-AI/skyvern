"""The tabs of a cloud browser session across stateless MCP tool calls. Each call opens its own connection to the
browser, so the order in which the tabs opened and the tab the client chose are kept in the shared cache."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.cache.factory import CacheFactory
from skyvern.schemas.browser_session_timeouts import MAX_EXTENDED_LIFETIME_SECONDS

if TYPE_CHECKING:
    from playwright.async_api import Page

    from .session_manager import SessionState

LOG = structlog.get_logger(__name__)

_TAB_TIMEOUT_SECONDS = 2
_CACHE_TIMEOUT_SECONDS = 2
_DATABASE_TIMEOUT_SECONDS = 2


async def _target_info(page: Page) -> dict[str, Any] | None:
    """What Chrome says about a tab: its own ID and the tab that opened it. None if there is no answer."""
    try:
        async with asyncio.timeout(_TAB_TIMEOUT_SECONDS):
            # Left attached: a detach waits for the tab's own process, and the call's connection ends soon anyway.
            session = await page.context.new_cdp_session(page)
            return (await session.send("Target.getTargetInfo"))["targetInfo"]
    except Exception:
        return None


@dataclass(eq=False)
class SessionTabs:
    """The open tabs of one browser session during one call, by Chrome's own ID, oldest first."""

    session_id: str
    organization_id: str | None = None
    _pages: dict[str, Page] = field(default_factory=dict)
    _silent: list[Page] = field(default_factory=list)
    _stored_order: list[str] = field(default_factory=list)
    _restored: bool = False

    @property
    def known(self) -> bool:
        """Whether this call can tell every open tab from the others, and knows the client's choice."""
        return self._restored and all(page.is_closed() for page in self._silent)

    @property
    def _order_key(self) -> str:
        return f"mcp_tabs:{self.session_id}:order"

    @property
    def _chosen_key(self) -> str:
        return f"mcp_tabs:{self.session_id}:chosen"

    def id_of(self, page: Page | None) -> str | None:
        return next((tab_id for tab_id, named in self._pages.items() if named is page), None)

    async def _name(self, pages: list[Page]) -> dict[str, str]:
        """Ask the tabs that are new in this call for their ID, and return which tab opened which. A tab that does
        not answer is asked only once."""
        unnamed = [page for page in pages if self.id_of(page) is None and page not in self._silent]
        infos = await asyncio.gather(*(_target_info(page) for page in unnamed))
        openers: dict[str, str] = {}
        for page, info in zip(unnamed, infos, strict=True):
            if info is None:
                self._silent.append(page)
            else:
                self._pages[info["targetId"]] = page
                openers[info["targetId"]] = info.get("openerId", "")
        return openers

    async def oldest_first(self, pages: list[Page]) -> list[Page]:
        """Sort open tabs by age. One that does not tell its ID comes first, so it never counts as the newest."""
        await self._name(pages)
        named = list(self._pages.values())
        return [page for page in pages if page not in named] + [page for page in named if page in pages]

    async def restore(self, state: SessionState) -> None:
        """Start the call in the tab that the client chose, else in the newest one."""
        try:
            if state.browser is None or len(pages := state.browser._browser_context.pages) < 2:
                self._restored = True
                return
            cache = CacheFactory.get_cache()
            async with asyncio.timeout(_CACHE_TIMEOUT_SECONDS):
                order, chosen = await asyncio.gather(cache.get(self._order_key), cache.get(self._chosen_key))
            self._stored_order = (order or "").split()
            openers = await self._name(pages)

            def depth(tab_id: str) -> int:
                opener = openers[tab_id]
                return depth(opener) + 1 if opener in openers else 0

            stored = [tab_id for tab_id in self._stored_order if tab_id in openers]
            # A tab is younger than the one that opened it. Nothing tells the age of the others, so their ID decides:
            # two calls at the same moment then agree.
            new = sorted(openers.keys() - set(stored), key=lambda tab_id: (depth(tab_id), tab_id))
            self._pages = {tab_id: self._pages[tab_id] for tab_id in (*stored, *new)}
            self._restored = True

            newest = (await self.oldest_first(pages))[-1]
            state._active_page = self._pages.get(chosen)
            if state._active_page is None:
                state._implicit_page = newest
            # Chrome draws only the tab in front: a screenshot of any other one waits until it times out. A run that
            # holds the session needs its own tab there.
            if state.browser._runnable_id is None:
                async with asyncio.timeout(_TAB_TIMEOUT_SECONDS):
                    await (state._active_page or newest).bring_to_front()
        except Exception:
            LOG.warning("Failed to restore a session's tabs", browser_session_id=self.session_id, exc_info=True)

    async def choose(self, page: Page | None, *, put_back: bool = False) -> bool:
        """Keep the client's choice for the next calls and the session's next run. False if the next call may not
        find it: a tool must not answer then as if it did. A tab that is only put back never replaces the open one
        that another call has chosen meanwhile."""
        tab_id = self.id_of(page)
        if page is None or tab_id is None:
            return False
        try:
            cache = CacheFactory.get_cache()
            if put_back:
                await self._name(page.context.pages)
            async with asyncio.timeout(_CACHE_TIMEOUT_SECONDS):
                chosen = self._pages.get(await cache.get(self._chosen_key)) if put_back else None
                if chosen is not None and not chosen.is_closed():
                    return True
                await cache.set(self._chosen_key, tab_id, ex=MAX_EXTENDED_LIFETIME_SECONDS)
        except Exception:
            LOG.warning("Failed to store the chosen tab", browser_session_id=self.session_id, exc_info=True)
            return False
        await self.start_next_run_in(tab_id)
        return True

    async def start_next_run_in(self, tab_id: str | None) -> None:
        """A run starts in the tab that the session's row names, and names its own there when it ends."""
        if tab_id is None or self.organization_id is None:
            return
        try:
            sessions = app.DATABASE.browser_sessions
        except RuntimeError:
            return  # A self-hosted MCP server starts no app.
        try:
            async with asyncio.timeout(_DATABASE_TIMEOUT_SECONDS):
                await sessions.set_current_target_id(self.session_id, self.organization_id, tab_id)
        except Exception:
            LOG.warning("Failed to hand a tab to the next run", browser_session_id=self.session_id, exc_info=True)

    async def save(self, state: SessionState) -> None:
        """Keep the order of the tabs for the next call. The only tab counts, too: one that opens later is newer."""
        try:
            if self._restored and state.browser is not None:
                await self._name(state.browser._browser_context.pages)
            open_tabs = [tab_id for tab_id, page in self._pages.items() if not page.is_closed()]
            if not self.known or not open_tabs or open_tabs == self._stored_order:
                return
            cache = CacheFactory.get_cache()
            async with asyncio.timeout(_CACHE_TIMEOUT_SECONDS):
                # Another call can have saved tabs in the meantime that this one never saw.
                latest = ((await cache.get(self._order_key)) or "").split()
                closed = set(self._stored_order) - set(open_tabs)
                order = [tab_id for tab_id in latest if tab_id not in closed]
                order += [tab_id for tab_id in open_tabs if tab_id not in order]
                if order != latest:
                    await cache.set(self._order_key, " ".join(order), ex=MAX_EXTENDED_LIFETIME_SECONDS)
        except Exception:
            LOG.warning("Failed to save a session's tabs", browser_session_id=self.session_id, exc_info=True)
