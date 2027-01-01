"""Backward-compatible re-exports from skyvern.cli.core.

MCP tools import from here; the canonical implementations live in core/.
"""

from __future__ import annotations

from skyvern.cli.core.client import get_skyvern
from skyvern.cli.core.session_manager import (
    BrowserNotAvailableError,
    SessionState,
    active_api_key_hash,
    begin_session_ref_publication,
    browser_session,
    clear_session_ref_map,
    close_current_session,
    current_api_key_hash,
    ensure_browser_hooks,
    get_current_session,
    get_page,
    get_session_ref,
    invalidate_session_ref_map,
    is_stdio_local_file_access_enabled,
    no_browser_error,
    page_ref_key,
    replace_session_ref_map,
    resolve_browser,
    session_ref_generation,
    set_current_session,
    start_next_run_in,
)

__all__ = [
    "BrowserNotAvailableError",
    "SessionState",
    "active_api_key_hash",
    "begin_session_ref_publication",
    "browser_session",
    "clear_session_ref_map",
    "close_current_session",
    "current_api_key_hash",
    "ensure_browser_hooks",
    "get_current_session",
    "get_page",
    "get_session_ref",
    "get_skyvern",
    "invalidate_session_ref_map",
    "is_stdio_local_file_access_enabled",
    "no_browser_error",
    "page_ref_key",
    "replace_session_ref_map",
    "resolve_browser",
    "session_ref_generation",
    "set_current_session",
    "start_next_run_in",
]
