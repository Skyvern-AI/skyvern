import structlog

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.experimentation.providers import NoOpExperimentationProvider

LOG = structlog.get_logger()

HAR_FILE_ENCRYPTION_FLAG = "HAR_FILE_ENCRYPTION"


async def har_file_encryption_enabled() -> bool:
    try:
        provider = app.EXPERIMENTATION_PROVIDER
        # Without PostHog (self-hosted) there is no kill switch to consult, so SKYVERN_ENCRYPT_HAR_FILES decides.
        if isinstance(provider, NoOpExperimentationProvider):
            return True
        return bool(
            await provider.is_feature_enabled_cached(
                HAR_FILE_ENCRYPTION_FLAG,
                settings.ENV,
                properties={"environment": settings.ENV},
            )
        )
    except Exception:
        LOG.warning("Failed to resolve HAR file encryption feature flag; HARs are stored unsealed", exc_info=True)
        return False
