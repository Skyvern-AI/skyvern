"""TTY detection utilities for agent-aware non-interactive mode."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from skyvern._cli_bootstrap import environment_at_start

from ._output import output_error

_TRUTHY_VALUES = {"1", "true", "yes"}
_QUESTIONS_OFF_NAMES = ("CI", "SKYVERN_NON_INTERACTIVE")


def questions_off() -> bool:
    """Return True if running in a CI or non-interactive context.

    Checks CI and SKYVERN_NON_INTERACTIVE against explicit truthy values
    (1, true, yes) so that setting them to "0" or "false" does not
    accidentally trigger non-interactive mode. In an .env file they have no effect.
    """
    environment = environment_at_start()
    return any(environment.get(name, "").lower() in _TRUTHY_VALUES for name in _QUESTIONS_OFF_NAMES)


def environment_for_commands() -> dict[str, str]:
    """Return the environment for the `skyvern` commands that this one starts."""
    # A loaded .env file may have added a name that turns questions off.
    at_start = environment_at_start()
    return {name: value for name, value in os.environ.items() if name in at_start or name not in _QUESTIONS_OFF_NAMES}


def own_env_values(*env_paths: Path) -> dict[str, str]:
    """Return what counts while questions are off: the environment, then the files that the person chose."""
    # Any other .env file of the current folder can be somebody else's, and nobody is there to look at its values.
    # The settings read a name in any letter case, and a later file wins.
    files = {
        name.upper(): value
        for env_path in env_paths
        for name, value in dotenv_values(env_path).items()
        if value is not None
    }
    at_start = {name.upper(): value for name, value in environment_at_start().items() if value}
    # An empty value counts as not set.
    return {name: value for name, value in (files | at_start).items() if value}


def is_interactive() -> bool:
    """Return True if questions are on and a terminal is there to answer them."""
    return not questions_off() and sys.stdin is not None and sys.stdin.isatty()


def require_interactive_or_flag(
    flag_value: Any,
    *,
    flag_name: str,
    message: str,
    env_var_prefix: str = "SKYVERN_CRED_",
    action: str = "",
    json_mode: bool = False,
) -> Any:
    """Return flag_value if provided, else check if interactive.

    If interactive (TTY), returns None so the caller can proceed with
    an interactive prompt. If non-interactive and no flag provided,
    exits with an actionable error message in the appropriate format.
    """
    if flag_value is not None:
        return flag_value
    if is_interactive():
        return None
    env_var = f"{env_var_prefix}{flag_name.upper().replace('-', '_')}"
    output_error(
        f"{message} Running in non-interactive mode.",
        hint=f"Set {env_var} or pass --{flag_name} <value>, or run in an interactive terminal. "
        f"Unset SKYVERN_NON_INTERACTIVE to re-enable prompts.",
        action=action,
        json_mode=json_mode,
    )
    raise SystemExit(1)  # unreachable — output_error is NoReturn
