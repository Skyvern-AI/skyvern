import structlog

from skyvern.forge import app
from skyvern.forge.sdk.experimentation.billing_tier import BILLING_TIER_PROPERTY, BillingTier

LOG = structlog.get_logger()

DISABLE_LEGACY_ENGINES_FLAG = "DISABLE_LEGACY_ENGINES"
LEGACY_ENGINE_DISABLED_ERROR_CODE = "legacy_engine_disabled"
DISABLE_ENGINE_CHOICE_FLAG = "DISABLE_ENGINE_CHOICE"
ENGINE_CHOICE_DISABLED_ERROR_CODE = "engine_choice_disabled"


async def _org_flag_enabled(flag: str, organization_id: str, billing_tier: BillingTier) -> bool:
    try:
        return bool(
            await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                flag,
                organization_id,
                properties={"organization_id": organization_id, BILLING_TIER_PROPERTY: billing_tier.value},
            )
        )
    except Exception:
        LOG.warning("Failed to resolve an engine flag; it reads as off", flag=flag, exc_info=True)
        return False


async def engine_flags(organization_id: str | None) -> tuple[bool, bool]:
    """(DISABLE_LEGACY_ENGINES, DISABLE_ENGINE_CHOICE) for this org: whether it may no longer pick skyvern-1.0 or
    skyvern-2.0, and whether it may no longer pick any engine, engine pin or task_v2 block. Never raises."""
    if not organization_id:
        return False, False
    try:
        billing_tier = await app.AGENT_FUNCTION.resolve_billing_tier(organization_id)
    except Exception:
        LOG.warning("Failed to resolve the billing tier; engine flags read as off", exc_info=True)
        return False, False
    return (
        await _org_flag_enabled(DISABLE_LEGACY_ENGINES_FLAG, organization_id, billing_tier),
        await _org_flag_enabled(DISABLE_ENGINE_CHOICE_FLAG, organization_id, billing_tier),
    )
