import structlog

from skyvern.config import settings
from skyvern.forge import app

LOG = structlog.get_logger()

HAR_FILE_ENCRYPTION_FLAG = "HAR_FILE_ENCRYPTION"


async def har_file_encryption_enabled() -> bool:
    try:
        provider = app.EXPERIMENTATION_PROVIDER
        # When the provider has no HAR kill switch, SKYVERN_ENCRYPT_HAR_FILES decides.
        if provider is not None and not provider.is_configured_for(HAR_FILE_ENCRYPTION_FLAG):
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
