from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from skyvern.forge import app

from .result import Artifact
from .session_manager import session_organization_id


def get_artifact_dir(session_id: str | None = None, run_id: str | None = None) -> Path:
    override = os.environ.get("SKYVERN_MCP_ARTIFACT_DIR")
    if override:
        return Path(override).expanduser() / (session_id or run_id or "anonymous") / "screenshots"
    base = Path.home() / ".skyvern" / "artifacts" / datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if session_id:
        return base / session_id
    if run_id:
        return base / run_id
    return base / "anonymous"


def _may_store() -> bool:
    try:
        agent_function = app.AGENT_FUNCTION
    except RuntimeError:
        return True  # The command line and the local MCP server start no app.
    try:
        organization_id = agent_function.get_mcp_request_organization_id()
    except ValueError:  # Ember calls the tools without an MCP request.
        organization_id = None
    return agent_function.may_record_runs(organization_id or session_organization_id())


def save_artifact(
    content: bytes,
    kind: str,
    filename: str,
    mime: str,
    session_id: str | None = None,
) -> Artifact | None:
    if not _may_store():
        return None
    dir_path = get_artifact_dir(session_id)
    dir_path.mkdir(parents=True, exist_ok=True)
    file_path = dir_path / filename
    file_path.write_bytes(content)
    return Artifact(kind=kind, path=str(file_path), mime=mime, bytes=len(content))
