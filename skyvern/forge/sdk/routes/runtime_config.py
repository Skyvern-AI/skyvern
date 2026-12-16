from typing import Literal

from pydantic import BaseModel, Field

from skyvern.config import CodeBlockMode, settings
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.settings_manager import SettingsManager

_SELF_HOSTED_ENVIRONMENTS = frozenset({"local", "selfhost", "selfhosted"})


class RuntimeConfig(BaseModel):
    # Every live view is a CDP screencast. UI builds that still choose a viewer from this field read it.
    browser_streaming_mode: Literal["cdp"] = "cdp"
    browser_streaming_label: str = "Local browser streaming"
    environment: str
    workflow_copilot_code_block_mode: bool | None = Field(
        default=None,
        description="Deprecated: the value of EMBER_CODE_BLOCK_MODE, kept for OSS UI v1.0.53 to v1.0.57.",
    )
    code_block_access: bool | None = None
    workflow_integration_updates_enabled: bool = False
    warnings: list[str] = []


@base_router.get("/config/runtime", include_in_schema=False, response_model_exclude_none=True)
@legacy_base_router.get("/config/runtime", include_in_schema=False, response_model_exclude_none=True)
async def get_runtime_config() -> RuntimeConfig:
    expose_oss_code_config = settings.ENV in _SELF_HOSTED_ENVIRONMENTS
    return RuntimeConfig(
        environment=settings.ENV,
        workflow_copilot_code_block_mode=settings.EMBER_CODE_BLOCK_MODE if expose_oss_code_config else None,
        code_block_access=(settings.CODE_BLOCK_MODE is CodeBlockMode.enabled if expose_oss_code_config else None),
        workflow_integration_updates_enabled=SettingsManager.get_settings().WORKFLOW_INTEGRATION_UPDATES_ENABLED,
    )
