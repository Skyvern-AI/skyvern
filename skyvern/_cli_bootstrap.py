import logging
import os
from collections.abc import MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from skyvern.utils.env_paths import EnvIntent

_DEFAULT_CLI_LOG_LEVEL = "WARNING"

_CLI_RUNTIME_PREPARED = False
_CLI_COMMAND_RUNNING = False
_ENVIRONMENT_AT_START: dict[str, str] | None = None

CLOUD_URL_OPT_IN_MESSAGE = (
    "Refusing to send an API key to the default production URL. "
    "Set SKYVERN_BASE_URL to the base URL of the Skyvern deployment that issued this API key."
)


def keep_environment_at_start() -> None:
    """Copy the environment before a command loads the .env files of the current folder into it."""
    global _ENVIRONMENT_AT_START
    _ENVIRONMENT_AT_START = dict(os.environ)


def environment_at_start() -> MutableMapping[str, str]:
    """Return what the person set themselves. In a process without that copy, it is the environment as it is now."""
    return os.environ if _ENVIRONMENT_AT_START is None else _ENVIRONMENT_AT_START


def is_cli_runtime() -> bool:
    """True only in processes that entered through a CLI command; API servers and temporal workers never set this."""
    return _CLI_RUNTIME_PREPARED


def mark_cli_command() -> None:
    """Label this process's API calls as the CLI; `skyvern run mcp` is also a CLI runtime but stays labelled MCP."""
    global _CLI_COMMAND_RUNNING
    _CLI_COMMAND_RUNNING = True


def is_cli_command() -> bool:
    return _CLI_COMMAND_RUNNING


_QUIET_CLI_LOGGERS = ("skyvern", "httpx", "litellm", "playwright", "httpcore")
_RUNTIME_LOGGING_CONFIGURED = False
_SILENCED_CLI_LOGGERS = ("posthog",)


def raise_unless_missing_optional_dependency(exc: ImportError, expected_modules: set[str]) -> None:
    if isinstance(exc, ModuleNotFoundError) and exc.name in expected_modules:
        return
    raise exc


def _resolve_cli_log_level_name() -> str:
    """Honor explicit process env while keeping CLI defaults quiet."""
    return os.environ.get("LOG_LEVEL", _DEFAULT_CLI_LOG_LEVEL).upper()


def configure_cli_bootstrap_logging() -> None:
    """Clamp CLI process logging before importing the command tree."""
    log_level_name = _resolve_cli_log_level_name()
    log_level = logging.getLevelName(log_level_name)
    if not isinstance(log_level, int):
        log_level = logging.WARNING
    logging.getLogger().setLevel(log_level)
    for logger_name in _QUIET_CLI_LOGGERS:
        logging.getLogger(logger_name).setLevel(log_level)
    for logger_name in _SILENCED_CLI_LOGGERS:
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.CRITICAL + 1)
        logger.propagate = False


def configure_cli_runtime_logging() -> None:
    """Configure full Skyvern logging after CLI env intent has been selected."""
    global _RUNTIME_LOGGING_CONFIGURED

    if _RUNTIME_LOGGING_CONFIGURED:
        return

    from skyvern.forge.sdk.forge_log import setup_logger  # noqa: PLC0415

    setup_logger()
    _RUNTIME_LOGGING_CONFIGURED = True


def prepare_cli_runtime(intent: "EnvIntent | str", uses_saved_key: bool = True) -> Path:
    """Load intent-scoped env files, then configure logging that imports settings."""
    global _CLI_RUNTIME_PREPARED

    from skyvern.utils.env_paths import load_backend_env_files  # noqa: PLC0415

    env_path = load_backend_env_files(intent=intent, uses_saved_key=uses_saved_key)
    configure_cli_runtime_logging()
    _CLI_RUNTIME_PREPARED = True
    return env_path
