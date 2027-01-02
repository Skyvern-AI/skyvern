import os
import sys
from pathlib import Path

import structlog
from dotenv import load_dotenv

from skyvern import analytics
from skyvern.config import settings
from skyvern.exceptions import require_server_extra_modules
from skyvern.forge.payload_limits import max_file_upload_ws_message_size

LOG = structlog.stdlib.get_logger()


def _build_reload_excludes() -> list[str]:
    # Pass directories so uvicorn's FileFilter uses depth-independent parents-check;
    # mkdir matters because is_dir() returns False on missing paths and demotes to glob.
    excludes: list[str] = []
    for raw_dir in (settings.TEMP_PATH, settings.ARTIFACT_STORAGE_PATH):
        if not raw_dir:
            continue
        abs_dir = Path(raw_dir).resolve()
        abs_dir.mkdir(parents=True, exist_ok=True)
        excludes.append(str(abs_dir))
    return excludes


def _verify_reload_excludes_cover_artifacts(reload_excludes: list[str]) -> None:
    from uvicorn.config import Config as _UvicornConfig  # noqa: PLC0415
    from uvicorn.supervisors.watchfilesreload import FileFilter as _FileFilter  # noqa: PLC0415

    # A miss lets watchfiles restart on artifact writes during long browser cleanups,
    # deadlocking the supervisor on Process.join.
    if not settings.ARTIFACT_STORAGE_PATH:
        return

    sample_artifact = (
        Path(settings.ARTIFACT_STORAGE_PATH).resolve() / "local" / "o_sample" / "scripts" / "s_sample" / "1" / "main.py"
    )
    cfg = _UvicornConfig(
        "skyvern.forge.api_app:create_api_app",
        reload=True,
        reload_excludes=reload_excludes,
        log_config=None,
    )
    # Outside the watched tree → watchfiles never sees writes here; exclude is moot.
    if not any(d in sample_artifact.parents for d in cfg.reload_dirs):
        return
    if _FileFilter(cfg)(sample_artifact):
        LOG.warning(
            "reload excludes do not cover a representative artifact path; "
            "long browser cleanups can wedge the uvicorn reload supervisor",
            sample_artifact=str(sample_artifact),
            reload_excludes=reload_excludes,
        )


if __name__ == "__main__":
    require_server_extra_modules("skyvern.forge", ("uvicorn",))

    import uvicorn

    from skyvern.forge.forge_app_initializer import _ensure_server_logging_configured

    _ensure_server_logging_configured()
    # Cloud settings register later, inside the app factory, so read the distribution from the configured modules.
    distribution = "cloud" if "cloud" in settings.ADDITIONAL_MODULES else settings.ANALYTICS_DISTRIBUTION
    analytics.capture("skyvern-oss-run-server", {"skyvern_distribution": distribution})
    port = settings.PORT
    LOG.info("Agent server starting.", host="0.0.0.0", port=port)
    load_dotenv()

    # Disable reload on Windows: uvicorn forces WindowsSelectorEventLoopPolicy when reload=True,
    # but Windows needs WindowsProactorEventLoopPolicy for async subprocess operations.
    disable_reload = os.getenv("SKYVERN_DEV_NO_RELOAD", "").lower() in ("1", "true", "yes")
    reload = settings.ENV == "local" and sys.platform != "win32" and not disable_reload

    reload_excludes: list[str] = []
    if reload:
        reload_excludes = _build_reload_excludes()
        _verify_reload_excludes_cover_artifacts(reload_excludes)

    uvicorn.run(
        "skyvern.forge.api_app:create_api_app",
        host="0.0.0.0",
        port=port,
        # Omit log_level= so uvicorn.Config.configure_logging() doesn't reset setup_logger()'s uvicorn.error WARNING.
        access_log=False,
        log_config={"version": 1, "disable_existing_loggers": False},
        # The event loop is single-threaded, so an unbounded queue degrades every request in it,
        # including the load balancer's health check. uvicorn's shed is path-blind, so this has to
        # stay above real per-task connection counts or it costs the heartbeat it is protecting.
        limit_concurrency=settings.API_LIMIT_CONCURRENCY,
        # uvloop can double-close a recycled fd after create_connection cancellation (MagicStack/uvloop#740).
        loop="asyncio",
        reload=reload,
        reload_excludes=reload_excludes,
        factory=True,
        timeout_keep_alive=settings.UVICORN_TIMEOUT_KEEP_ALIVE,
        ws="skyvern.forge.ws_protocol:FlowControlledWebSocketsProtocol",
        ws_max_size=max_file_upload_ws_message_size(settings.MAX_UPLOAD_FILE_SIZE),
        # Let cdp_input emit its 120s setup-time close before Uvicorn's liveness timeout.
        ws_ping_interval=20.0,
        ws_ping_timeout=120.0,
    )
