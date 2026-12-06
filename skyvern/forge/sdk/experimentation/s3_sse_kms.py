import time

import structlog

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.experimentation.providers import BaseExperimentationProvider, NoOpExperimentationProvider

LOG = structlog.get_logger()

S3_SSE_KMS_WRITES_FLAG = "S3_SSE_KMS_WRITES"

_FAILURE_LOG_INTERVAL_SECONDS = 600
_last_failure_logged_at: float | None = None


def sse_kms_kill_switch_unavailable(provider: BaseExperimentationProvider) -> bool:
    # Without PostHog (self-hosted) there is no kill switch to consult, so the key setting decides.
    return isinstance(provider, NoOpExperimentationProvider)


async def s3_sse_kms_writes_enabled(provider: BaseExperimentationProvider | None = None) -> bool:
    # Environment-scoped on purpose: a global kill switch, so every write in one environment resolves the same way.
    global _last_failure_logged_at
    try:
        resolver = provider or app.EXPERIMENTATION_PROVIDER
        if sse_kms_kill_switch_unavailable(resolver):
            return True
        return bool(
            await resolver.is_feature_enabled_cached(
                S3_SSE_KMS_WRITES_FLAG,
                settings.ENV,
                properties={"environment": settings.ENV},
            )
        )
    except Exception:
        now = time.monotonic()
        if _last_failure_logged_at is None or now - _last_failure_logged_at >= _FAILURE_LOG_INTERVAL_SECONDS:
            _last_failure_logged_at = now
            LOG.warning(
                "Failed to resolve S3 SSE-KMS writes feature flag; writes skip the configured key", exc_info=True
            )
        return False
