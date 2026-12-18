import structlog

from skyvern.forge import app
from skyvern.forge.sdk.experimentation.billing_tier import BILLING_TIER_PROPERTY, BillingTier

LOG = structlog.get_logger()

DISABLE_LEGACY_ENGINES_FLAG = "DISABLE_LEGACY_ENGINES"
LEGACY_ENGINE_DISABLED_ERROR_CODE = "legacy_engine_disabled"


async def legacy_engines_disabled(organization_id: str | None, billing_tier: BillingTier | None = None) -> bool:
    """Whether this org may no longer pick skyvern-1.0 or skyvern-2.0 when it builds or edits a workflow. Never raises."""
    if not organization_id:
        return False
    try:
        if billing_tier is None:
            billing_tier = await app.AGENT_FUNCTION.resolve_billing_tier(organization_id)
        return bool(
            await app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached(
                DISABLE_LEGACY_ENGINES_FLAG,
                organization_id,
                properties={"organization_id": organization_id, BILLING_TIER_PROPERTY: billing_tier.value},
            )
        )
    except Exception:
        LOG.warning("Failed to resolve DISABLE_LEGACY_ENGINES; legacy engines stay available", exc_info=True)
        return False
