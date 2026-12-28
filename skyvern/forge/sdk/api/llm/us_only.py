from __future__ import annotations

from typing import TYPE_CHECKING

from skyvern.forge.sdk.api.llm.custom_llm_registry import is_custom_llm_key
from skyvern.forge.sdk.api.llm.exceptions import USOnlyModelRequiredError
from skyvern.forge.sdk.core import skyvern_context

if TYPE_CHECKING:
    from skyvern.forge.sdk.schemas.organizations import Organization


def us_only_default_llm_key(*default_llm_keys: str | None) -> str | None:
    """An unregistered built-in key also counts so this process refuses calls instead of using the platform default."""
    built_in_keys = [key for key in default_llm_keys if key and not is_custom_llm_key(key)]
    if not built_in_keys:
        return None
    # The MCP server imports this module through the task schemas and must start without litellm.
    from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry  # noqa: PLC0415

    for key in built_in_keys:
        if not LLMConfigRegistry.is_registered(key) or LLMConfigRegistry.is_us_only(key):
            return key
    return None


def run_us_only_llm_key() -> str | None:
    context = skyvern_context.current()
    if context is None:
        return None
    return us_only_default_llm_key(context.org_default_llm_key, context.org_default_secondary_llm_key)


def require_us_only_route(llm_key: str | None) -> None:
    if not run_us_only_llm_key():
        return
    from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry  # noqa: PLC0415

    if not llm_key or not LLMConfigRegistry.is_us_only(llm_key):
        raise USOnlyModelRequiredError(llm_key)


def hold_context_to_us_only(organization: Organization) -> None:
    if us_only_default_llm_key(organization.default_llm_key, organization.default_secondary_llm_key):
        context = skyvern_context.current()
        if context is None:
            context = skyvern_context.SkyvernContext(organization_id=organization.organization_id)
            skyvern_context.set(context)
        context.org_default_llm_key = organization.default_llm_key
        context.org_default_secondary_llm_key = organization.default_secondary_llm_key
