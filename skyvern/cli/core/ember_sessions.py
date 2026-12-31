"""The copilot browser-session registry, importable without the MCP session manager and its SDK client."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from skyvern.forge.sdk.ember.turn_origin import is_self_heal_session_id
from skyvern.forge.sdk.forge_log import current_codeblock_log_redactor

if TYPE_CHECKING:
    from .session_manager import SessionState

# Process-wide registry for copilot browser sessions. Keys always carry the
# owning organization so authenticated HTTP requests cannot address another
# tenant's entry even when the browser session ID is known.
# Tool handlers find the session here because SkyvernOverlayMCPServer gives each
# call a fresh request scope, which hides the caller's scoped_session() from them.
_ember_sessions: dict[tuple[str, str], list[SessionState]] = {}


def register_ember_session(session_id: str, state: SessionState, *, organization_id: str) -> None:
    """Register a pre-configured browser session for cross-task lookup.

    The registry is process-local and in-memory: entries do not survive a
    process restart and are not shared across uvicorn workers. Callers that
    need cross-process continuity must reconnect via the cloud session API.
    """
    if not organization_id:
        raise ValueError("organization_id is required for a copilot browser session")
    if state.organization_id not in {None, organization_id}:
        raise ValueError("session state belongs to a different organization")
    if is_self_heal_session_id(session_id):
        os.environ.pop("DEBUGP", None)
        redactor = current_codeblock_log_redactor()
        if redactor is not None:
            state._codeblock_redactor = redactor
    state.organization_id = organization_id
    state.tab_state_persists = True
    registrations = _ember_sessions.setdefault((organization_id, session_id), [])
    if not any(registered is state for registered in registrations):
        registrations.append(state)


def unregister_ember_session(
    session_id: str,
    *,
    organization_id: str,
    expected_state: SessionState | None = None,
) -> None:
    """Remove one exact registration, or every registration for explicit cleanup callers."""
    key = (organization_id, session_id)
    if expected_state is None:
        _ember_sessions.pop(key, None)
        return
    registrations = _ember_sessions.get(key)
    if registrations is None:
        return
    registrations[:] = [registered for registered in registrations if registered is not expected_state]
    if not registrations:
        _ember_sessions.pop(key, None)


def active_ember_session_ids() -> set[str]:
    """Browser-session IDs currently bound to an active copilot turn."""
    return {session_id for _, session_id in _ember_sessions}


def registered_ember_session(session_id: str, *, organization_id: str) -> SessionState | None:
    registrations = _ember_sessions.get((organization_id, session_id))
    return registrations[-1] if registrations else None
