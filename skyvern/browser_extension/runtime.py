from __future__ import annotations

import asyncio
import errno
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

import structlog

from skyvern.browser_extension.auth import load_or_create_pairing_token
from skyvern.browser_extension.broker_client import BrokerClient
from skyvern.browser_extension.cdp_adapter import TabReconnectEvent
from skyvern.browser_extension.errors import BrowserExtensionError, ExtensionRequestError
from skyvern.browser_extension.event_order import EventHold
from skyvern.browser_extension.protocol import is_tab_close_request, supports_handback
from skyvern.browser_extension.relay import ExtensionRelayServer
from skyvern.browser_extension.target_registry import VirtualTargetRegistry
from skyvern.browser_extension.workstation_grant import workstation_grant_path
from skyvern.utils.contained_effects import contained_effect

LOG = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page

_PORT_ENV = "SKYVERN_BROWSER_EXTENSION_PORT"
_BROKER_ENV = "SKYVERN_BROWSER_EXTENSION_BROKER"
_DEFAULT_PORT = 19777
_PAIRING_BUSY_WAIT_SECONDS = 30.0
_PAGE_TARGET_ACQUISITION_TIMEOUT_SECONDS = 2.0
_RECONNECT_RECORD_TTL_SECONDS = 60.0
_MAX_RECONNECT_RECORDS = 64


@dataclass
class TabReconnectRecord:
    state: Literal["pending", "done", "failed"]
    new_target_id: str | None = None
    outcome: asyncio.Event = field(default_factory=asyncio.Event)
    timestamp: float = field(default_factory=time.monotonic)


class _Adapter(Protocol):
    @property
    def cdp_ws_url(self) -> str: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def handle_extension_event(self, event: str, params: dict) -> None: ...

    async def on_extension_disconnect(self) -> None: ...

    def target_attachment_snapshot(self, target_id: str) -> bool: ...

    def scoped_tab_id_for_target(self, target_id: str) -> int | None: ...

    def set_tab_reconnect_listener(self, listener: Callable[[TabReconnectEvent], None] | None) -> None: ...


class _Relay(Protocol):
    bound_port: int
    scoped_tabs: list[dict]

    @property
    def connected(self) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def wait_connected(self, timeout: float) -> bool: ...

    async def request(self, op: str, args: dict, timeout: float = 30.0, *, hold: EventHold | None = None) -> dict: ...

    async def ensure_root_lease(self) -> dict | None: ...
    async def list_scoped_tabs(self) -> list[dict]: ...

    async def release_tab(self, tab_id: int) -> None: ...


@dataclass
class _TabClose:
    pending: int = 0
    removed: bool = False
    needs_closed_event: bool = False


class _TabRequests:
    def __init__(self, relay: _Relay) -> None:
        self._relay = relay
        self._closes: dict[int, _TabClose] = {}
        self._handbacks: WeakValueDictionary[int, asyncio.Event] = WeakValueDictionary()
        self._removals: WeakValueDictionary[int, asyncio.Future[bool]] = WeakValueDictionary()

    @property
    def connected(self) -> bool:
        return self._relay.connected

    @property
    def scoped_tabs(self) -> list[dict]:
        return self._relay.scoped_tabs

    @scoped_tabs.setter
    def scoped_tabs(self, tabs: list[dict]) -> None:
        self._relay.scoped_tabs = tabs

    async def ensure_root_lease(self) -> dict | None:
        return await self._relay.ensure_root_lease()

    async def release_tab(self, tab_id: int) -> None:
        await self._relay.release_tab(tab_id)

    def watch_close(self, tab_id: int) -> asyncio.Event | None:
        if tab_id in self._closes:
            return None
        # Detach can remove the tab from scope before the hand-back reads its own close signal.
        return self._handbacks.setdefault(tab_id, asyncio.Event())

    def watch_removal(self, tab_id: int) -> asyncio.Future[bool]:
        return self._removals.setdefault(tab_id, asyncio.get_running_loop().create_future())

    def fail_removal_watches(self) -> None:
        for removal in self._removals.values():
            removal.set_result(False)
        self._removals.clear()

    def scope_removed(self, tab_id: int, *, closed: bool) -> None:
        if (removal := self._removals.pop(tab_id, None)) is not None:
            removal.set_result(closed)
        if (record := self._closes.get(tab_id)) is not None:
            record.removed = True
            if closed:
                record.needs_closed_event = False
            self._forget_settled_close(tab_id, record)

    def _forget_settled_close(self, tab_id: int, record: _TabClose) -> None:
        if record.removed and not record.pending and not record.needs_closed_event:
            del self._closes[tab_id]

    async def request(self, op: str, args: dict, timeout: float = 30.0, *, hold: EventHold | None = None) -> dict:
        if not is_tab_close_request(op, args):
            return await self._relay.request(op, args, timeout=timeout, hold=hold)
        tab_id = args["tabId"]
        if (signal := self._handbacks.pop(tab_id, None)) is not None:
            signal.set()
        record = self._closes.setdefault(tab_id, _TabClose())
        record.removed = False
        record.pending += 1
        # A debugger reply confirms dispatch, but only tabs.remove observes a cancelled close dialog.
        if op == "debugger.send":
            record.needs_closed_event = True
        try:
            result = await self._relay.request(op, args, timeout=timeout, hold=hold)
        except ExtensionRequestError as exc:
            if exc.code == "TAB_NOT_FOUND":
                record.pending -= 1
                self._forget_settled_close(tab_id, record)
            raise
        record.pending -= 1
        self._forget_settled_close(tab_id, record)
        return result


_relay_factory: type[ExtensionRelayServer] = ExtensionRelayServer
_adapter_factory: Callable[[VirtualTargetRegistry, _TabRequests], _Adapter] | None = None


def _open_browser_process(command: list[str], *, windows: bool) -> bool:
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    options["creationflags" if windows else "start_new_session"] = 0x00000208 if windows else True
    try:
        subprocess.Popen(command, **options)
    except OSError:
        return False
    return True


class BrowserExtensionRuntime:
    _instance: BrowserExtensionRuntime | None = None
    _lock = asyncio.Lock()

    def __init__(self, relay: _Relay, adapter: _Adapter | None = None) -> None:
        self._relay = relay
        self._requests = _TabRequests(relay)
        self._adapter = adapter if adapter is not None else _create_adapter(VirtualTargetRegistry(), self._requests)
        self._extension_version: str | None = None
        self._stopped = False
        self._page_target_ids: WeakKeyDictionary[Any, str] = WeakKeyDictionary()
        self._last_page_target_ids: WeakKeyDictionary[Page, str] = WeakKeyDictionary()
        self._tab_reconnects: dict[str, TabReconnectRecord] = {}
        self._reconnect_replacement_pages: WeakSet[Page] = WeakSet()
        self._page_target_binding_tasks: WeakKeyDictionary[Any, asyncio.Task[str | None]] = WeakKeyDictionary()
        self._page_close_hooks: WeakSet[Any] = WeakSet()
        self._adapter.set_tab_reconnect_listener(self._on_tab_reconnect)

    @classmethod
    async def get_or_start(cls, port: int | None = None) -> BrowserExtensionRuntime:
        async with cls._lock:
            if cls._instance is not None:
                return cls._instance

            resolved_port = _resolve_port(port)
            if _broker_requested() and not _broker_platform_supported():
                LOG.info(
                    "browser_extension_broker_unsupported_platform_using_legacy",
                    code="UNSUPPORTED_PLATFORM",
                    platform=sys.platform,
                )

            async def handle_event(event: str, params: dict) -> None:
                if event == "extension.hello":
                    version = params.get("extensionVersion")
                    runtime._extension_version = version if isinstance(version, str) else None
                elif event == "scope.tabRemoved" and type(tab_id := params.get("tabId")) is int:
                    runtime._requests.scope_removed(tab_id, closed=params.get("reason") == "closed")
                await runtime._adapter.handle_extension_event(event, params)

            async def on_disconnect() -> None:
                runtime._extension_version = None
                runtime._requests.fail_removal_watches()
                await runtime._adapter.on_extension_disconnect()

            if broker_mode_enabled():
                broker = BrokerClient(resolved_port, handle_event, on_disconnect)
                runtime = cls(broker)
                try:
                    await runtime._adapter.start()
                    await broker.start()
                except BaseException:
                    await _cleanup_failed_start(broker, runtime._adapter)
                    raise

                cls._instance = runtime
                return runtime

            token = load_or_create_pairing_token()
            relay = _relay_factory(token, resolved_port, handle_event, on_disconnect, order_debugger_events=True)
            runtime = cls(relay)
            adapter = runtime._adapter

            try:
                await adapter.start()
                await relay.start()
            except OSError as exc:
                await _cleanup_failed_start(relay, adapter)
                if exc.errno == errno.EADDRINUSE:
                    raise BrowserExtensionError(
                        f"Another Skyvern MCP session likely owns the browser-extension bridge on port {resolved_port}; "
                        f"close that session, or set {_PORT_ENV} to a free port and update the bridge port in the Skyvern "
                        "extension popup to match"
                    ) from exc
                raise
            except BaseException:
                await _cleanup_failed_start(relay, adapter)
                raise

            cls._instance = runtime
            return runtime

    @classmethod
    def instance(cls) -> BrowserExtensionRuntime | None:
        return cls._instance

    @property
    def cdp_ws_url(self) -> str:
        return self._adapter.cdp_ws_url

    @property
    def extension_connected(self) -> bool:
        return self._relay.connected

    def set_shared_tab_start(self, enabled: bool) -> None:
        if isinstance(self._relay, BrokerClient):
            self._relay.shared_tab_start = enabled

    async def wait_for_extension(self, timeout: float = 10.0) -> bool:
        return await self._relay.wait_connected(timeout)

    def _prune_tab_reconnects(self) -> None:
        cutoff = time.monotonic() - _RECONNECT_RECORD_TTL_SECONDS
        for target_id, record in list(self._tab_reconnects.items()):
            if record.timestamp < cutoff or len(self._tab_reconnects) > _MAX_RECONNECT_RECORDS:
                self._tab_reconnects.pop(target_id)
                record.state = "failed"
                record.outcome.set()

    def _on_tab_reconnect(self, event: TabReconnectEvent) -> None:
        record = self._tab_reconnects.get(event.target_id)
        if event.state == "pending" or record is None:
            if record is not None:
                record.state = "failed"
                record.outcome.set()
            self._tab_reconnects.pop(event.target_id, None)
            record = TabReconnectRecord(state=event.state)
            self._tab_reconnects[event.target_id] = record
        record.state = event.state
        record.new_target_id = event.new_target_id
        record.timestamp = time.monotonic()
        if event.state != "pending":
            record.outcome.set()
        self._prune_tab_reconnects()

    async def page_target_id(self, page: Page) -> str | None:
        try:
            return await self._target_id_for_page(page)
        except Exception as exc:  # noqa: BLE001 - Identity lookup must not fail an otherwise usable tool.
            LOG.debug("browser_extension_page_identity_failed", error_type=type(exc).__name__)
            return None

    def browser_tab_id(self, page: Page) -> int | None:
        """Chrome's own tab number, as in the broker's lease file. None until page_target_id binds the page."""
        target_id = self._page_target_ids.get(page)
        return self._adapter.scoped_tab_id_for_target(target_id) if target_id is not None else None

    def last_page_target_id(self, page: Page) -> str | None:
        return self._last_page_target_ids.get(page)

    def tab_reconnect(self, target_id: str) -> TabReconnectRecord | None:
        self._prune_tab_reconnects()
        return self._tab_reconnects.get(target_id)

    async def wait_for_tab_reconnect(self, record: TabReconnectRecord, timeout: float) -> None:
        await asyncio.wait_for(record.outcome.wait(), timeout=timeout)

    async def find_page_for_target(self, context: BrowserContext, target_id: str) -> Page | None:
        pages = [page for page in context.pages if not page.is_closed()]
        for page in pages:
            if self._page_target_ids.get(page) == target_id:
                return page
        target_ids = await asyncio.gather(*(self.page_target_id(page) for page in pages))
        return next(
            (page for page, identity in zip(pages, target_ids) if identity == target_id and not page.is_closed()),
            None,
        )

    async def is_reconnect_replacement(self, page: Page) -> bool:
        if page in self._reconnect_replacement_pages:
            return True
        self._prune_tab_reconnects()
        if not self._tab_reconnects:
            return False
        target_id = await self.page_target_id(page)
        replacement = target_id is not None and any(
            record.state in {"pending", "done"} and target_id in {old_target_id, record.new_target_id}
            for old_target_id, record in self._tab_reconnects.items()
        )
        if replacement:
            self._reconnect_replacement_pages.add(page)
        return replacement

    async def page_debugger_attached(self, page: Any) -> bool:
        if self._page_is_closed(page) or not self._runtime_is_connected():
            self._invalidate_page_binding(page)
            return False
        try:
            target_id = await self._target_id_for_page(page)
            if target_id is None or not self._runtime_is_connected() or self._page_is_closed(page):
                return False
            return self._adapter.target_attachment_snapshot(target_id)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_page_attachment_snapshot_failed", error_type=type(exc).__name__)
            return False

    async def _target_id_for_page(self, page: Any) -> str | None:
        try:
            target_id = self._page_target_ids.get(page)
        except TypeError:
            return None
        if target_id is not None:
            return target_id

        self._install_page_close_hook(page)
        try:
            binding_task = self._page_target_binding_tasks.get(page)
        except TypeError:
            return None
        if binding_task is None:
            binding_task = asyncio.create_task(self._bind_page_target(page))
            self._page_target_binding_tasks[page] = binding_task

            def remove_binding_task(finished_task: asyncio.Future[str | None]) -> None:
                try:
                    if self._page_target_binding_tasks.get(page) is finished_task:
                        self._page_target_binding_tasks.pop(page, None)
                except TypeError:
                    return

            binding_task.add_done_callback(remove_binding_task)
        try:
            target_id = await asyncio.shield(binding_task)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if binding_task.cancelled() and (current_task is None or current_task.cancelling() == 0):
                return None
            raise
        if target_id is not None and not self._page_is_closed(page) and self._runtime_is_connected():
            self._page_target_ids[page] = target_id
            self._last_page_target_ids[page] = target_id
        return target_id

    async def _bind_page_target(self, page: Any) -> str | None:
        if self._page_is_closed(page) or not self._runtime_is_connected():
            return None
        acquisition_task = asyncio.create_task(page.context.new_cdp_session(page))
        cdp_session: Any = None
        try:
            done, _ = await asyncio.wait(
                {acquisition_task},
                timeout=_PAGE_TARGET_ACQUISITION_TIMEOUT_SECONDS,
            )
            if not done:
                acquisition_task.add_done_callback(self._schedule_late_page_target_alias_detach)
                return None
            cdp_session = acquisition_task.result()
            result = await asyncio.wait_for(cdp_session.send("Target.getTargetInfo"), timeout=2.0)
            target_info = result.get("targetInfo") if isinstance(result, dict) else None
            target_id = target_info.get("targetId") if isinstance(target_info, dict) else None
            return target_id if isinstance(target_id, str) and target_id else None
        except asyncio.CancelledError:
            if not acquisition_task.done():
                acquisition_task.add_done_callback(self._schedule_late_page_target_alias_detach)
            elif cdp_session is None:
                self._schedule_late_page_target_alias_detach(acquisition_task)
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_page_target_binding_failed", error_type=type(exc).__name__)
            return None
        finally:
            if cdp_session is not None:
                await self._detach_page_target_alias(cdp_session)

    def _schedule_late_page_target_alias_detach(self, acquisition_task: asyncio.Task[Any]) -> None:
        if acquisition_task.cancelled():
            return
        try:
            cdp_session = acquisition_task.result()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_late_page_target_acquisition_failed", error_type=type(exc).__name__)
            return
        if cdp_session is not None:
            asyncio.create_task(self._detach_page_target_alias(cdp_session))

    @staticmethod
    async def _detach_page_target_alias(cdp_session: Any) -> None:
        try:
            await asyncio.wait_for(cdp_session.detach(), timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            with contained_effect(
                "browser_extension_page_target_alias_detach_failed",
                error_type=type(exc).__name__,
            ):
                LOG.debug("browser_extension_page_target_alias_detach_failed", error_type=type(exc).__name__)

    def _install_page_close_hook(self, page: Any) -> None:
        try:
            if page in self._page_close_hooks:
                return
            page.once("close", lambda *_: self._invalidate_page_binding(page))
            self._page_close_hooks.add(page)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_page_close_hook_failed", error_type=type(exc).__name__)

    def _invalidate_page_binding(self, page: Any) -> None:
        with suppress(TypeError):
            self._page_target_ids.pop(page, None)
            binding_task = self._page_target_binding_tasks.pop(page, None)
            self._page_close_hooks.discard(page)
            if binding_task is not None:
                binding_task.cancel()

    def _clear_page_bindings(self) -> None:
        for binding_task in list(self._page_target_binding_tasks.values()):
            binding_task.cancel()
        self._page_target_ids.clear()
        self._page_target_binding_tasks.clear()
        self._page_close_hooks.clear()

    @staticmethod
    def _page_is_closed(page: Any) -> bool:
        try:
            return page.is_closed()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_page_closed_check_failed", error_type=type(exc).__name__)
            return True

    def _runtime_is_connected(self) -> bool:
        try:
            return self.extension_connected
        except Exception as exc:  # noqa: BLE001
            LOG.debug("browser_extension_connection_check_failed", error_type=type(exc).__name__)
            return False

    async def broker_build_status(self) -> dict[str, Any] | None:
        """Broker-reported extension_build status, or None outside broker mode."""
        if not isinstance(self._relay, BrokerClient):
            return None
        return await self._relay.broker_status()

    @staticmethod
    def describe_reported_build_hash(status: dict[str, Any]) -> str:
        return status.get("extensionReportedBuildHash") or "no hash reported (pre-dates this check)"

    async def close_page_tab(self, page: Page) -> dict[str, Any]:
        if self._page_is_closed(page) or not self._runtime_is_connected():
            raise BrowserExtensionError("The selected page is no longer available")
        target_id = await self._target_id_for_page(page)
        tab_id = self._adapter.scoped_tab_id_for_target(target_id) if target_id is not None else None
        if tab_id is None or self._page_is_closed(page):
            raise BrowserExtensionError("The selected page is no longer in the controlled scope")
        closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def on_close(*_: object) -> None:
            if not closed.done():
                closed.set_result(None)

        page.on("close", on_close)
        try:
            removal = self._requests.watch_removal(tab_id)
            try:
                result = await self._requests.request("tabs.remove", {"tabId": tab_id})
            except ExtensionRequestError as exc:
                if exc.code != "TAB_NOT_FOUND":
                    raise
                # A rejected removal also answers TAB_NOT_FOUND: only the scope removal reason proves the close.
                await asyncio.wait((removal, closed), return_when=asyncio.FIRST_COMPLETED)
                if not removal.done() or not removal.result():
                    raise
                result = {}
            if result.get("kept") is not True and not self._page_is_closed(page):
                await closed
            return result
        finally:
            page.remove_listener("close", on_close)

    async def hand_back_page_tab(self, page: Page) -> int | Literal["upgrade_required", "close_requested"]:
        if not supports_handback(self._extension_version):
            return "upgrade_required"
        await self._target_id_for_page(page)
        tab_id = self.browser_tab_id(page)
        if tab_id is None or self._page_is_closed(page) or not self._runtime_is_connected():
            raise BrowserExtensionError("The selected page is no longer in the controlled scope")
        if not supports_handback(self._extension_version):
            return "upgrade_required"
        close_requested = self._requests.watch_close(tab_id)
        if close_requested is None:
            return "close_requested"
        closed = asyncio.Event()

        def on_close(*_: object) -> None:
            closed.set()

        page.on("close", on_close)
        try:
            await self._requests.request("debugger.detach", {"tabId": tab_id})
            await closed.wait()
        except (BrowserExtensionError, TimeoutError):
            if close_requested.is_set():
                return "close_requested"
            raise
        finally:
            page.remove_listener("close", on_close)
        return "close_requested" if close_requested.is_set() else tab_id

    async def fill_input(self, page: Any, selector: str, text: str, *, timeout: float = 5.0) -> dict[str, Any]:
        """Send fixed input data to the selected page; never evaluate caller source."""
        deadline = int(time.time() * 1000 + min(timeout, 30.0) * 1000)
        if self._page_is_closed(page) or not self._runtime_is_connected():
            raise BrowserExtensionError("The selected page is no longer available")
        target_id = await self._target_id_for_page(page)
        tab_id = self._adapter.scoped_tab_id_for_target(target_id) if target_id is not None else None
        if tab_id is None or self._page_is_closed(page):
            raise BrowserExtensionError("The selected page is no longer in the controlled scope")
        if time.time() * 1000 >= deadline:
            raise TimeoutError("The fixed fill expired before it could be sent")
        return await self._relay.request(
            "dom.fill",
            {"tabId": tab_id, "selector": selector, "text": text, "deadline": deadline},
            timeout=min(timeout, 30.0),
        )

    @staticmethod
    def open_extension_url(url: str) -> bool:
        if sys.platform == "darwin":
            executable = shutil.which("open")
            if executable is None:
                return False
            for app_name in ("Google Chrome", "Google Chrome Beta", "Google Chrome Dev", "Google Chrome Canary"):
                try:
                    subprocess.run(
                        [executable, "-a", app_name, url],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except (OSError, subprocess.CalledProcessError):
                    continue
                return True
            return False

        if sys.platform.startswith("linux"):
            for browser_name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
                executable = shutil.which(browser_name)
                if executable is None:
                    continue
                if _open_browser_process([executable, url], windows=False):
                    return True
            return False

        if sys.platform == "win32":
            roots = (
                os.environ.get("LOCALAPPDATA"),
                os.environ.get("PROGRAMFILES"),
                os.environ.get("PROGRAMFILES(X86)"),
            )
            for root in roots:
                if not root:
                    continue
                executable = Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if not executable.is_file():
                    continue
                if _open_browser_process([str(executable), url], windows=True):
                    return True
        return False

    def open_pairing_page(self) -> bool:
        if isinstance(self._relay, BrokerClient):
            return False
        embedded_relay = cast(ExtensionRelayServer, self._relay)
        nonce = embedded_relay.get_or_create_pairing_nonce()
        url = f"http://127.0.0.1:{embedded_relay.bound_port}/pair#{nonce}"
        return self.open_extension_url(url)

    async def is_client_approved(self) -> bool:
        """Broker-reported approval for this client. False outside broker mode or when the broker cannot answer."""
        if not isinstance(self._relay, BrokerClient):
            return False
        try:
            status = await self._relay.pairing_status()
        except Exception as exc:  # noqa: BLE001 - An unanswered status check is not an approval.
            LOG.debug("browser_extension_pairing_status_failed", error_type=type(exc).__name__)
            return False
        return status.get("approved") is True

    async def begin_pairing(self) -> bool:
        """Open this client's one-click pairing page after any current approval completes."""
        if not isinstance(self._relay, BrokerClient):
            return self.open_pairing_page()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PAIRING_BUSY_WAIT_SECONDS
        while True:
            try:
                result = await self._relay.begin_pairing()
            except BrowserExtensionError as exc:
                error_code = getattr(exc, "code", None)
                if error_code == "EXTENSION_UPGRADE_REQUIRED":
                    raise
                if error_code != "PAIRING_BUSY":
                    LOG.debug("browser_extension_pairing_begin_failed", error_type=type(exc).__name__)
                    return False
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                try:
                    status = await self._relay.pairing_status()
                except Exception as status_exc:
                    LOG.debug(
                        "browser_extension_pairing_status_failed",
                        error_type=type(status_exc).__name__,
                    )
                    return False
                if status.get("owned") is True:
                    return True
                if status.get("active") is True:
                    await asyncio.sleep(min(0.1, remaining))
                continue
            except Exception as exc:
                LOG.debug("browser_extension_pairing_begin_failed", error_type=type(exc).__name__)
                return False
            if result.get("opened") is True:
                return True
            pairing_url = result.get("pairingUrl")
            return isinstance(pairing_url, str) and self.open_extension_url(pairing_url)

    async def shutdown(self) -> None:
        cls = type(self)
        async with cls._lock:
            if self._stopped:
                return
            self._stopped = True
            self.set_shared_tab_start(False)
            self._clear_page_bindings()
            try:
                await self._relay.stop()
            finally:
                try:
                    await self._adapter.stop()
                finally:
                    if cls._instance is self:
                        cls._instance = None

    @staticmethod
    def extension_dir() -> Path:
        return Path(__file__).resolve().parent / "extension"

    @staticmethod
    def configured_port() -> int:
        return _resolve_port(None)


def _create_adapter(registry: VirtualTargetRegistry, relay: _TabRequests) -> _Adapter:
    if _adapter_factory is not None:
        return _adapter_factory(registry, relay)
    from skyvern.browser_extension.cdp_adapter import ExtensionCdpAdapter

    return ExtensionCdpAdapter(registry, relay)


def _resolve_port(port: int | None) -> int:
    if port is not None:
        resolved_port = port
    else:
        environment_port = os.environ.get(_PORT_ENV)
        if environment_port is None:
            resolved_port = _DEFAULT_PORT
        else:
            try:
                resolved_port = int(environment_port)
            except ValueError as exc:
                raise BrowserExtensionError(f"{_PORT_ENV} must be an integer port") from exc
    if type(resolved_port) is not int or not 1 <= resolved_port <= 65535:
        raise BrowserExtensionError(f"{_PORT_ENV} must be a port between 1 and 65535")
    return resolved_port


async def _cleanup_failed_start(relay: _Relay, adapter: _Adapter) -> None:
    try:
        await relay.stop()
    except Exception:
        LOG.exception("failed to stop browser extension relay after startup error")
    try:
        await adapter.stop()
    except Exception:
        LOG.exception("failed to stop browser extension adapter after startup error")


def broker_mode_enabled() -> bool:
    return _broker_requested() and _broker_platform_supported()


def _broker_requested() -> bool:
    return os.environ.get(_BROKER_ENV) != "0"


def _broker_platform_supported() -> bool:
    return os.name == "posix" and sys.platform != "win32"


async def warm_broker_daemon(port: int | None = None) -> None:
    async def ignore_event(event: str, params: dict) -> None:
        pass

    client = BrokerClient(_resolve_port(port), ignore_event, auto_spawn=True, operator=True)
    try:
        await client.start()
    finally:
        await client.stop()


async def release_broker_place_after_session_close() -> bool:
    instance = BrowserExtensionRuntime.instance()
    if instance is None or not isinstance(instance._relay, BrokerClient) or not workstation_grant_path().exists():
        return False
    await instance.shutdown()
    LOG.info("browser_extension_broker_place_released")
    return True
