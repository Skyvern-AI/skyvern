from __future__ import annotations

from hashlib import sha256
from typing import Any

from skyvern.forge.sdk.workflow.definition_limits import (
    parse_bounded_identity_template_source,
    render_bounded_identity_template,
)

_PROFILE_SEGMENT_PATH = "profile_segments"
_PROFILE_SEGMENT_DIGEST_LENGTH = 24


def normalize_browser_profile_key(browser_profile_key: str | None) -> str | None:
    if browser_profile_key is None:
        return None
    stripped = browser_profile_key.strip()
    return stripped or None


def validate_browser_profile_key(browser_profile_key: str | None) -> str | None:
    normalized = normalize_browser_profile_key(browser_profile_key)
    if normalized is None:
        return None
    parse_bounded_identity_template_source(normalized)
    return normalized


def render_browser_profile_key(
    browser_profile_key: str | None,
    parameters: dict[str, Any],
) -> str | None:
    normalized = normalize_browser_profile_key(browser_profile_key)
    if normalized is None:
        return None
    rendered = render_bounded_identity_template(normalized, parameters)
    return rendered.strip() or None


def build_workflow_browser_session_storage_key(
    workflow_permanent_id: str,
    rendered_browser_profile_key: str | None,
) -> str:
    digest = build_browser_profile_key_digest(rendered_browser_profile_key)
    return build_workflow_browser_session_storage_key_from_digest(workflow_permanent_id, digest)


def build_workflow_browser_session_storage_key_from_digest(
    workflow_permanent_id: str,
    digest: str | None,
) -> str:
    if not digest:
        return workflow_permanent_id
    return f"{workflow_permanent_id}/{_PROFILE_SEGMENT_PATH}/{digest}"


def build_browser_profile_key_digest(rendered_browser_profile_key: str | None) -> str:
    rendered = rendered_browser_profile_key.strip() if rendered_browser_profile_key else ""
    if not rendered:
        return ""
    return sha256(rendered.encode("utf-8")).hexdigest()[:_PROFILE_SEGMENT_DIGEST_LENGTH]
