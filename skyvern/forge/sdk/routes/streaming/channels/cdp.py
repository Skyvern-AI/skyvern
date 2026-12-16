"""
A channel for connecting to a persistent browser instance.

What this channel looks like:

    [API Server] <--> [Browser (CDP)]

Channel data:

    CDP protocol data, with Playwright thrown in.
"""

from __future__ import annotations

import asyncio
import typing as t

import structlog
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from skyvern.config import settings
from skyvern.webeye.cdp_connection import (
    connect_over_cdp_with_diagnostics,
    is_local_pbs_cdp_url,
    is_managed_session_router_cdp_url,
    redact_cdp_url,
    resolve_local_pbs_cdp_url,
)
from skyvern.webeye.cdp_credentials import session_router_session_id
from skyvern.webeye.driver_connection import close_driver_connection_on_transport_loss
from skyvern.webeye.main_world_eval import default_evaluate_to_main_world, evaluate_in_main_world
from skyvern.webeye.session_router_dial import session_router_dial

if t.TYPE_CHECKING:
    from skyvern.forge.sdk.schemas.persistent_browser_sessions import AddressablePersistentBrowserSession

LOG = structlog.get_logger()


class ChannelContext(t.Protocol):
    """The connection identity a CdpChannel dials with. Members are read-only
    properties so implementations may delegate to live channel state (a
    session's browser_address can rotate mid-connection)."""

    @property
    def organization_id(self) -> str: ...

    @property
    def x_api_key(self) -> str: ...

    @property
    def browser_session(self) -> AddressablePersistentBrowserSession | None: ...

    @property
    def identity(self) -> dict[str, t.Any]: ...


class CdpChannel:
    """A CDP channel backed by browser session context."""

    def __new__(cls, *_: t.Iterable[t.Any], **__: t.Mapping[str, t.Any]) -> t.Self:  # noqa: N805
        if cls is CdpChannel:
            raise TypeError("CdpChannel class cannot be instantiated directly.")

        return super().__new__(cls)

    def __init__(self, *, context: ChannelContext) -> None:
        self.context = context
        # --
        self.browser: Browser | None = None
        self.browser_context: BrowserContext | None = None
        self.page: Page | None = None
        self.pw: Playwright | None = None
        self.url: str | None = None
        # Set True by a terminal stop() so the browser "disconnected" callback (registered
        # in connect()) does not resurrect the connection during teardown. close() stays
        # reconnect-neutral because connect() calls it to recycle a dropped connection.
        self._closing = False

    @property
    def class_name(self) -> str:
        return self.__class__.__name__

    @property
    def identity(self) -> t.Dict[str, t.Any]:
        base = self.context.identity

        # This mapping is splatted into every log line this channel writes, and the url it holds
        # is the session's own address — which carries the session token.
        return base | {"cdp_url": redact_cdp_url(self.url)}

    async def connect(self, cdp_url: str | None = None) -> t.Self:
        """
        Idempotent.
        """

        # A channel torn down by stop() never reconnects: this also neutralizes a
        # reconnect task the "disconnected" callback may have scheduled just before teardown.
        if self._closing:
            return self

        if self.browser and self.browser.is_connected():
            return self

        await self.close()

        if cdp_url:
            url = cdp_url
        elif self.context.browser_session and self.context.browser_session.browser_address:
            url = self.context.browser_session.browser_address
        else:
            url = settings.BROWSER_REMOTE_DEBUGGING_URL

        url = resolve_local_pbs_cdp_url(url)

        headers: dict[str, str] | None = None
        browser_session = self.context.browser_session
        if browser_session is not None and (
            session_router_session_id(url) is not None
            or is_managed_session_router_cdp_url(url, browser_session.persistent_browser_session_id)
        ):
            # Read now, not at stream start, so a reconnect after a key rotation dials with the new key.
            dial = await session_router_dial(
                url, browser_session.organization_id, browser_session_id=browser_session.persistent_browser_session_id
            )
            url = dial.url
            headers = dial.headers
        elif self.context.x_api_key:
            headers = {"x-api-key": self.context.x_api_key}

        self.url = url

        LOG.info(f"{self.class_name} connecting to CDP", **self.identity)

        pw = self.pw
        if pw is None:
            pw = await async_playwright().start()
            close_driver_connection_on_transport_loss(pw)
            default_evaluate_to_main_world(pw)

        self.pw = pw

        if self.context.browser_session and is_local_pbs_cdp_url(url):
            headers = headers or {}
            headers["X-Session-Id"] = self.context.browser_session.persistent_browser_session_id

        def on_close() -> None:
            if self._closing:
                return
            LOG.warning(
                f"{self.class_name} closing because the persistent browser disconnected itself.", **self.identity
            )
            close_task = asyncio.create_task(self.close())
            close_task.add_done_callback(lambda _: asyncio.create_task(self.connect()))  # TODO: avoid blind reconnect

        self.browser = await connect_over_cdp_with_diagnostics(
            pw,
            url,
            headers=headers if headers else None,
            validate_browser_address=False,
        )
        self.browser.on("disconnected", on_close)

        await self.apply_download_behavior(self.browser)

        contexts = self.browser.contexts
        if contexts:
            LOG.info(f"{self.class_name} using existing browser context", **self.identity)
            self.browser_context = contexts[0]
        else:
            LOG.warning(f"{self.class_name} No existing browser context found, creating new one", **self.identity)
            self.browser_context = await self.browser.new_context()

        pages = self.browser_context.pages
        if pages:
            self.page = pages[0]
            LOG.info(f"{self.class_name} connected to page", **self.identity)
        else:
            LOG.warning(f"{self.class_name} No pages found in browser context", **self.identity)

        LOG.info(f"{self.class_name} connected successfully", **self.identity)

        return self

    async def apply_download_behavior(self, browser: Browser) -> t.Self:
        org_id = self.context.organization_id

        browser_session_id = (
            self.context.browser_session.persistent_browser_session_id if self.context.browser_session else None
        )

        download_path = f"/app/downloads/{org_id}/{browser_session_id}" if browser_session_id else "/app/downloads/"

        cdp_session = await browser.new_browser_cdp_session()

        await cdp_session.send(
            "Browser.setDownloadBehavior",
            {
                "behavior": "allow",
                "downloadPath": download_path,
                "eventsEnabled": True,
            },
        )

        await cdp_session.detach()

        return self

    async def close(self) -> None:
        LOG.info(f"{self.class_name} closing connection", **self.identity)

        try:
            if self.browser:
                try:
                    await self.browser.close()
                except Exception:
                    pass
                self.browser = None
        finally:
            # Release the driver even when browser.close() raised on a dead target;
            # a skipped stop() orphans the node subprocess for the process lifetime.
            if self.pw:
                try:
                    await self.pw.stop()
                except Exception:
                    LOG.warning(f"{self.class_name} failed to stop playwright driver", **self.identity, exc_info=True)
                self.pw = None

            self.browser_context = None
            self.page = None

        LOG.info(f"{self.class_name} closed", **self.identity)

    async def stop(self) -> t.Self:
        """Terminal close: unlike close() (which connect() reuses to recycle a dropped
        connection), stop() marks the channel closing so the browser "disconnected"
        callback registered in connect() cannot resurrect a fresh driver."""
        self._closing = True
        await self.close()
        return self

    async def evaluate_js(
        self,
        expression: str,
        arg: str | int | float | bool | list | dict | None = None,
    ) -> str | int | float | bool | list | dict | None:
        await self.connect()

        if not self.page:
            raise RuntimeError(f"{self.class_name} evaluate_js: not connected to a page. Call connect() first.")

        LOG.info(f"{self.class_name} evaluating js", expression=expression[:100], **self.identity)

        try:
            result = await evaluate_in_main_world(self.page, expression, arg)
            LOG.info(f"{self.class_name} evaluated js successfully", **self.identity)
            return result
        except Exception:
            LOG.exception(f"{self.class_name} failed to evaluate js", expression=expression, **self.identity)
            raise
