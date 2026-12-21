"""Shared session operations for MCP tools and CLI commands."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from skyvern.client.types.extensions import Extensions
from skyvern.client.types.persistent_browser_type import PersistentBrowserType
from skyvern.schemas.runs import GeoTarget, ProxyLocation, ProxyLocationInput, proxy_location_to_request


@dataclass
class SessionCreateResult:
    session_id: str | None
    local: bool = False
    headless: bool = False
    timeout_minutes: int | None = None
    app_url: str | None = None


@dataclass
class SessionCloseResult:
    session_id: str | None
    closed: bool = True


@dataclass
class SessionInfo:
    session_id: str
    status: str | None
    started_at: str | None
    timeout: int | None
    runnable_id: str | None = None
    available: bool = False


_SESSION_DETAIL_FIELDS = (
    "browser_type",
    "browser_profile_id",
    "browser_settings_receipt",
    "warning",
    "remaining_lifetime_seconds",
)


def session_detail_fields(session: Any) -> dict[str, Any]:
    """The browser-session response fields that are set. Read defensively: the typed SDK model may not declare them."""
    details: dict[str, Any] = {}
    for name in _SESSION_DETAIL_FIELDS:
        value = getattr(session, name, None)
        if value is None:
            continue
        details[name] = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    return details


def coerce_proxy_location(proxy_location: ProxyLocationInput | str | None) -> ProxyLocationInput:
    if proxy_location is None or isinstance(proxy_location, (GeoTarget, ProxyLocation)):
        return proxy_location
    if isinstance(proxy_location, dict):
        return GeoTarget.model_validate(proxy_location)

    stripped = proxy_location.strip()
    try:
        parsed_proxy_location = json.loads(stripped)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(parsed_proxy_location, dict):
            return GeoTarget.model_validate(parsed_proxy_location)
        raise ValueError("Proxy location JSON must be a GeoTarget object.")

    try:
        return ProxyLocation(stripped)
    except ValueError as exc:
        raise ValueError(
            f"Unknown proxy location: {stripped!r}. Expected a valid enum value or a GeoTarget JSON object."
        ) from exc


async def do_session_create(
    skyvern: Any,
    timeout: int = 60,
    proxy_location: ProxyLocationInput | str | None = None,
    extensions: list[Extensions] | None = None,
    browser_profile_id: str | None = None,
    generate_browser_profile: bool = False,
    browser_type: PersistentBrowserType | None = None,
    local: bool = False,
    headless: bool = False,
    connect_browser: bool = True,
) -> tuple[Any, SessionCreateResult]:
    """Create browser session. Returns (browser, result)."""
    if local:
        if browser_profile_id is not None or generate_browser_profile:
            raise ValueError(
                "browser_profile_id and generate_browser_profile are only supported for cloud sessions, not local=True."
            )
        browser = await skyvern.launch_local_browser(headless=headless)
        return browser, SessionCreateResult(session_id=None, local=True, headless=headless)

    proxy = coerce_proxy_location(proxy_location)
    if not connect_browser:
        create_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "proxy_location": proxy_location_to_request(proxy),
        }
        if extensions is not None:
            create_kwargs["extensions"] = extensions
        if browser_profile_id is not None:
            create_kwargs["browser_profile_id"] = browser_profile_id
        if browser_type is not None:
            create_kwargs["browser_type"] = browser_type
        if generate_browser_profile:
            create_kwargs["generate_browser_profile"] = True
        browser_session = await skyvern.create_browser_session(**create_kwargs)
        session_id = browser_session.browser_session_id
        return None, SessionCreateResult(
            session_id=session_id,
            timeout_minutes=timeout,
            app_url=browser_session.app_url,
        )

    launch_kwargs: dict[str, Any] = {"timeout": timeout, "proxy_location": proxy}
    if extensions is not None:
        launch_kwargs["extensions"] = extensions
    if browser_profile_id is not None:
        launch_kwargs["browser_profile_id"] = browser_profile_id
    if browser_type is not None:
        launch_kwargs["browser_type"] = browser_type
    if generate_browser_profile:
        launch_kwargs["generate_browser_profile"] = True
    browser = await skyvern.launch_cloud_browser(**launch_kwargs)
    session_id = browser.browser_session_id
    return browser, SessionCreateResult(
        session_id=session_id,
        timeout_minutes=timeout,
    )


async def do_session_close(skyvern: Any, session_id: str) -> SessionCloseResult:
    """Close a browser session by ID."""
    await skyvern.close_browser_session(session_id)
    return SessionCloseResult(session_id=session_id)


async def do_session_list(skyvern: Any) -> list[SessionInfo]:
    """List all browser sessions."""
    sessions = await skyvern.get_browser_sessions()
    return [
        SessionInfo(
            session_id=s.browser_session_id,
            status=s.status,
            started_at=s.started_at.isoformat() if s.started_at else None,
            timeout=s.timeout,
            runnable_id=s.runnable_id,
            # started_at is the client-visible half of the readiness signal: the session worker
            # sets it in the same write that makes the browser reachable, while an address alone
            # can be minted before one exists.
            available=s.runnable_id is None and s.started_at is not None and s.browser_address is not None,
        )
        for s in sessions
    ]
