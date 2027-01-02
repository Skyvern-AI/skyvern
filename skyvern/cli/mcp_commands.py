"""CLI commands for switching local MCP client configs and managing optional saved profiles."""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, cast
from urllib.parse import urlparse, urlunparse

import structlog
import typer
import yaml
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.syntax import Syntax
from rich.table import Table

from skyvern.utils.env_paths import EnvIntent, read_backend_env_value

from .commands._output import output_error
from .commands._tty import questions_off
from .console import console
from .lazy import SkyvernTyperGroup
from .setup_commands import (
    _DEVIN_DESKTOP,
    _MCP_REMOTE_PACKAGE,
    _backup_config,
    _claude_code_global_config_path,
    _claude_code_project_config_path,
    _claude_desktop_config_path,
    _codex_config_path,
    _cursor_config_path,
    _devin_config_path,
    _find_server_key,
    _get_env_credentials,
    _load_mcp_config,
    _load_openclaw_config,
    _load_opencode_config,
    _load_yaml_config,
    _mask_key,
    _mask_secrets,
    _normalize_openclaw_remote_entry,
    _openclaw_config_path,
    _opencode_config_path,
    _save_yaml_config,
    _skyvern_user_config_dir,
    _walk_nested_path,
    _warn_json_normalization,
    _windsurf_config_path,
    _write_mcp_config,
)

mcp_app = typer.Typer(
    cls=SkyvernTyperGroup,
    help="Manage local MCP configs and optional saved Skyvern profiles.",
    no_args_is_help=True,
)
profile_app = typer.Typer(cls=SkyvernTyperGroup, help="Manage saved Skyvern MCP profiles.", no_args_is_help=True)
mcp_app.add_typer(profile_app, name="profile")
LOG = structlog.get_logger(__name__)

_ENV_SOURCE = "env/.env"
_MANUAL_SOURCE_NAME = "Manual entry"
_CLAUDE_CODE_PROJECT = "Claude Code (project)"
_CLAUDE_DESKTOP = "Claude Desktop"
_CODEX = "Codex"
_OPENCODE = "OpenCode"
# The header in the docs' entry for Claude Desktop. mcp-remote fills it in from the `env` of the entry.
_KEY_FROM_ENV = "x-api-key:${SKYVERN_API_KEY}"
# These fields name the server and the key.
_MAIN_FIELDS = {"url", "headers", "http_headers", "command", "args", "env", "environment"}
# These fields do not. The last two are the tool lists of Codex, Hermes, and OpenClaw.
_SIDE_FIELDS = {"type", "transport", "oauth_resource", "tools", "toolFilter"}
_MCP_PATH_RE = re.compile(r"/mcp(/x/[^/]+)?/?$")
_DEFAULT_BASE_URL = "https://api.skyvern.com"
_PROFILE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CONFIG_FORMAT_JSON = "json"
_CONFIG_FORMAT_JSONC = "jsonc"
_CONFIG_FORMAT_JSON5 = "json5"
_CONFIG_FORMAT_CODEX = "codex_toml"
_CONFIG_FORMAT_YAML = "yaml"
_CONFIG_FORMAT_OPENCODE = "opencode"


@dataclass(frozen=True)
class MCPProfile:
    name: str
    api_key: str
    base_url: str


@dataclass(frozen=True)
class SwitchTarget:
    name: str
    config_path: Path
    entry_key: str | None
    entry: dict | None
    config_format: str = _CONFIG_FORMAT_JSON
    error: str | None = None
    entry_path: list[str] | None = None


@dataclass
class ProfileChoice:
    label: str
    profile: MCPProfile
    sources: list[str]
    saved_name: str | None = None


@dataclass(frozen=True)
class SwitchTargetSpec:
    name: str
    config_path_fn: Callable[[], Path]
    config_format: str = _CONFIG_FORMAT_JSON
    entry_path: list[str] | None = None


def _sanitize_prompt_response(value: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    return "".join(ch for ch in cleaned if ch.isprintable()).strip()


def _prompt_text(prompt: str, *, default: str | None = None, password: bool = False) -> str:
    return _sanitize_prompt_response(Prompt.ask(prompt, default=default, password=password))


def _ask_choice(prompt: str, *, choices: list[str], default: str | None = None) -> str:
    allowed = set(choices)
    while True:
        response = _prompt_text(prompt, default=default)
        if response in allowed:
            return response
        console.print(f"[red]Invalid choice. Enter one of: {', '.join(choices)}[/red]")


def _profile_store_dir() -> Path:
    return _skyvern_user_config_dir() / "mcp-profiles"


def _profile_slug(name: str) -> str:
    slug = _PROFILE_FILENAME_RE.sub("-", name.strip()).strip("-.").lower()
    if not slug:
        raise typer.BadParameter("Profile name must include at least one letter or number.")
    return slug


def _profile_path(name: str) -> Path:
    return _profile_store_dir() / f"{_profile_slug(name)}.json"


def _normalize_base_url(base_url: str) -> str:
    normalized = base_url.strip()
    if not normalized:
        raise typer.BadParameter("Base URL cannot be empty.")

    parsed = urlparse(normalized)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise typer.BadParameter("Base URL must start with http:// or https://")

    # "/mcp/x/<scope>" is the same server with a smaller set of tools.
    path = _MCP_PATH_RE.sub("", parsed.path.rstrip("/"))

    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", "")).rstrip("/")


def _profile_to_mcp_url(base_url: str) -> str:
    return f"{_normalize_base_url(base_url)}/mcp/"


def _build_profile(name: str, api_key: str, base_url: str) -> MCPProfile:
    clean_name = name.strip()
    clean_key = api_key.strip()
    if not clean_name:
        raise typer.BadParameter("Profile name cannot be empty.")
    if not clean_key:
        raise typer.BadParameter("API key cannot be empty.")

    return MCPProfile(
        name=clean_name,
        api_key=clean_key,
        base_url=_normalize_base_url(base_url),
    )


def _load_profile_from_path(path: Path) -> MCPProfile:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object.")

    name = data.get("name", "")
    api_key = data.get("api_key", "")
    base_url = data.get("base_url", "")
    for field_name, value in (("name", name), ("api_key", api_key), ("base_url", base_url)):
        if not isinstance(value, str):
            raise ValueError(f"{path} field '{field_name}' must be a string.")

    return _build_profile(
        name,
        api_key,
        base_url,
    )


def _list_profiles() -> list[MCPProfile]:
    store_dir = _profile_store_dir()
    if not store_dir.exists():
        return []

    profiles: list[MCPProfile] = []
    for path in sorted(store_dir.glob("*.json")):
        try:
            profiles.append(_load_profile_from_path(path))
        except Exception as exc:
            console.print(f"[yellow]Skipping invalid profile {path.name}: {exc}[/yellow]")

    return sorted(profiles, key=lambda profile: profile.name.lower())


def _load_profile(name: str) -> MCPProfile:
    path = _profile_path(name)
    if not path.exists():
        console.print(f"[red]No saved MCP profile named '{name}'.[/red]")
        raise typer.Exit(code=1)
    try:
        return _load_profile_from_path(path)
    except Exception as exc:
        console.print(f"[red]Failed to load profile '{name}': {exc}[/red]")
        raise typer.Exit(code=1) from exc


def _save_profile(profile: MCPProfile, overwrite: bool = False) -> Path:
    path = _profile_path(profile.name)
    if path.exists() and not overwrite:
        console.print(
            f"[red]Profile '{profile.name}' already exists at {path}. Re-run with --overwrite to replace it.[/red]"
        )
        raise typer.Exit(code=1)

    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass

    payload = {
        "name": profile.name,
        "api_key": profile.api_key,
        "base_url": profile.base_url,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return path


def _prompt_for_manual_source(default_base_url: str) -> MCPProfile:
    api_key = _prompt_text("Skyvern API key", password=True)
    base_url = _prompt_text("Skyvern base URL (remote configs derive /mcp automatically)", default=default_base_url)
    return _build_profile(_MANUAL_SOURCE_NAME, api_key, base_url)


def _server_base_url(address: object) -> str:
    try:
        return _normalize_base_url(str(address))
    except (typer.BadParameter, ValueError):
        return ""


def _server_block_key(config_format: str) -> str:
    if config_format in (_CONFIG_FORMAT_CODEX, _CONFIG_FORMAT_YAML):
        return "mcp_servers"
    return "mcpServers"


def _load_codex_config(config_path: Path) -> tuple[dict | None, str | None]:
    import toml  # noqa: PLC0415

    if not config_path.exists():
        return {}, None

    try:
        existing = toml.loads(config_path.read_text(encoding="utf-8"))
    except toml.TomlDecodeError:
        return None, f"Cannot parse {config_path}. Fix the TOML and re-run."

    if not isinstance(existing, dict):
        return None, f"{config_path} must contain a top-level TOML table."

    servers = existing.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        return None, f"{config_path} has invalid `mcp_servers`; expected a TOML table."

    return existing, None


def _load_switch_config(config_path: Path, config_format: str) -> tuple[dict | None, str | None]:
    if config_format == _CONFIG_FORMAT_CODEX:
        return _load_codex_config(config_path)
    if config_format == _CONFIG_FORMAT_JSON5:
        return _load_openclaw_config(config_path)
    if config_format == _CONFIG_FORMAT_OPENCODE:
        return _load_opencode_config(config_path)
    if config_format == _CONFIG_FORMAT_YAML:
        data = _load_yaml_config(config_path)
        if data is None:
            return None, f"Cannot parse {config_path}. Fix the YAML and re-run."
        return data, None
    return _load_mcp_config(config_path, allow_comments=config_format == _CONFIG_FORMAT_JSONC)


def _write_codex_config(config_path: Path, config: dict, create_backup: bool = True) -> Path | None:
    import toml  # noqa: PLC0415

    backup_path: Path | None = None
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if create_backup and config_path.exists():
        backup_path = _backup_config(config_path)

    content = toml.dumps(config)
    if not content.endswith("\n"):
        content += "\n"
    config_path.write_text(content, encoding="utf-8")
    return backup_path


def _write_switch_config(config_path: Path, config: dict, config_format: str) -> Path | None:
    if config_format == _CONFIG_FORMAT_CODEX:
        return _write_codex_config(config_path, config, create_backup=True)
    if config_format == _CONFIG_FORMAT_YAML:
        backup_path: Path | None = None
        if config_path.exists():
            backup_path = _backup_config(config_path)
        _save_yaml_config(config_path, config)
        return backup_path
    return _write_mcp_config(config_path, config, create_backup=True)


def _hermes_config_path() -> Path:
    return Path.home() / ".hermes" / "config.yaml"


def _switch_target_specs() -> list[SwitchTargetSpec]:
    specs = [
        SwitchTargetSpec("Claude Code (global)", _claude_code_global_config_path),
        SwitchTargetSpec(_CLAUDE_CODE_PROJECT, _claude_code_project_config_path),
        SwitchTargetSpec(_CLAUDE_DESKTOP, _claude_desktop_config_path),
        SwitchTargetSpec("Cursor", _cursor_config_path),
        SwitchTargetSpec(_DEVIN_DESKTOP, _devin_config_path, config_format=_CONFIG_FORMAT_JSONC),
        SwitchTargetSpec("Windsurf", _windsurf_config_path, config_format=_CONFIG_FORMAT_JSONC),
        SwitchTargetSpec(_CODEX, _codex_config_path, config_format=_CONFIG_FORMAT_CODEX),
        SwitchTargetSpec(
            "OpenClaw",
            _openclaw_config_path,
            config_format=_CONFIG_FORMAT_JSON5,
            entry_path=["mcp", "servers"],
        ),
        SwitchTargetSpec(
            _OPENCODE,
            _opencode_config_path,
            config_format=_CONFIG_FORMAT_OPENCODE,
            entry_path=["mcp"],
        ),
        SwitchTargetSpec("Hermes", _hermes_config_path, config_format=_CONFIG_FORMAT_YAML),
    ]
    # Discover per-profile Hermes configs alongside the global one
    profiles_dir = Path.home() / ".hermes" / "profiles"
    if profiles_dir.is_dir():
        for profile_dir in sorted(profiles_dir.iterdir()):
            profile_config = profile_dir / "config.yaml"
            if profile_dir.is_dir() and profile_config.exists():
                profile_name = profile_dir.name

                def _make_path_fn(p: Path = profile_config) -> Path:
                    return p

                specs.append(
                    SwitchTargetSpec(
                        f"Hermes ({profile_name})",
                        _make_path_fn,
                        config_format=_CONFIG_FORMAT_YAML,
                    )
                )
    return specs


def _read_entry(entry: dict | None, app: str = "") -> tuple[str, str, str]:
    """Kind, server address, and API key of an entry in a form that `skyvern setup`, the docs, or the web app write.

    Any other entry is "unsupported": the switch leaves it as it is and offers no key from it.
    """
    unsupported = "unsupported", "", ""
    entry = entry or {}
    headers_field = "http_headers" if app == _CODEX else "headers"
    env_field = "environment" if app == _OPENCODE else "env"
    headers, env = entry.get(headers_field, {}), entry.get(env_field, {})
    command, args = entry.get("command"), entry.get("args", [])
    if not (isinstance(headers, dict) and isinstance(env, dict) and isinstance(args, list)):
        return unsupported

    words = command if isinstance(command, list) else [command, *args]
    program = Path(str(words[0])).stem if words else ""
    # Other numbers, switches, and lists are settings that an app adds. They stay.
    fields = {name for name, value in entry.items() if name in _MAIN_FIELDS or isinstance(value, (str, dict))}
    fields -= _SIDE_FIELDS

    if fields in ({"url"}, {"url", headers_field}):
        if not headers.keys() <= {"x-api-key", "X-Skyvern-Scope"}:
            return unsupported
        kind, address, api_key = "remote http", entry["url"], headers.get("x-api-key", "")
    elif not fields <= {"command", "args", env_field}:
        return unsupported
    elif words[1:5] == ["-m", "skyvern", "run", "mcp"] or [program, *words[1:3]] == ["skyvern", "run", "mcp"]:
        kind, address, api_key = "local stdio", env.get("SKYVERN_BASE_URL", ""), env.get("SKYVERN_API_KEY", "")
    elif program == "npx" and isinstance(command, str):
        package, address, option, header, *rest = [*(args[1:] if args[:1] == ["-y"] else args), "", "", "", ""]
        if (
            not re.fullmatch(r"mcp-remote(@[^@\s]+)?", str(package))
            or option != "--header"
            or not str(header).startswith("x-api-key:")
            or any(str(word).startswith("--header") for word in rest)
        ):
            return unsupported
        kind, api_key = "mcp-remote bridge", header.removeprefix("x-api-key:")
        if app == _CLAUDE_DESKTOP and header == _KEY_FROM_ENV:
            # An older version of the switch changed only `env`: then the key is for the server that `env` names.
            same_server = _server_base_url(env.get("SKYVERN_BASE_URL", address)) == _server_base_url(address)
            api_key = env.get("SKYVERN_API_KEY") if same_server else ""
    else:
        return unsupported

    # Apps fill in a reference such as ${NAME} from different environments, so its value is not known here.
    if any(not isinstance(value, str) or re.search(r"[${]", value) for value in (address, api_key)):
        return unsupported
    if kind != "local stdio" and not _server_base_url(address):
        return unsupported
    return kind, address.strip(), api_key.strip()


def _entry_kind(entry: dict | None, app: str = "") -> str:
    return _read_entry(entry, app)[0]


def _new_entry_command(target: SwitchTarget) -> str:
    """The line that replaces the entry of this app by one that we write."""
    if target.name == _CODEX:
        return f"codex mcp add {target.entry_key} --url {_profile_to_mcp_url(_DEFAULT_BASE_URL)}"
    if target.name == "OpenClaw":
        # Setup keeps the other fields of an OpenClaw entry.
        return f"openclaw mcp unset {target.entry_key} && skyvern setup openclaw"
    app = {
        "Claude Code (global)": "claude-code --global",
        _CLAUDE_CODE_PROJECT: "claude-code --project",
        _CLAUDE_DESKTOP: "claude",
        _DEVIN_DESKTOP: "windsurf",
    }.get(target.name, target.name.split(" ")[0].lower())
    return f"skyvern setup {app}"


def _append_profile_choice(
    choices_by_key: dict[tuple[str, str], ProfileChoice],
    *,
    label: str,
    profile: MCPProfile,
    source: str,
    saved_name: str | None = None,
) -> None:
    key = (profile.api_key, profile.base_url)
    existing = choices_by_key.get(key)
    if existing is None:
        choices_by_key[key] = ProfileChoice(
            label=label,
            profile=profile,
            sources=[source],
            saved_name=saved_name,
        )
        return

    if source not in existing.sources:
        existing.sources.append(source)

    if saved_name and existing.saved_name is None:
        existing.label = label
        existing.saved_name = saved_name


def _profile_from_target(target: SwitchTarget) -> MCPProfile | None:
    kind, address, api_key = _read_entry(target.entry, target.name)
    base_url = _server_base_url(address)
    # `skyvern setup --url` accepts any path, and no base URL leads back to such an address.
    leads_back = kind == "local stdio" or _MCP_PATH_RE.search(address)
    if not api_key or not base_url or not leads_back:
        return None

    return MCPProfile(name=f"{target.name} current", api_key=api_key, base_url=base_url)


def _collect_profile_choices(discovered: list[SwitchTarget]) -> list[ProfileChoice]:
    choices_by_key: dict[tuple[str, str], ProfileChoice] = {}

    env_key, env_base_url = _get_env_credentials()
    if env_key:
        env_profile = _build_profile("Current environment", env_key, env_base_url or _DEFAULT_BASE_URL)
        _append_profile_choice(
            choices_by_key,
            label="Current environment",
            profile=env_profile,
            source=_ENV_SOURCE,
        )

    for saved_profile in _list_profiles():
        _append_profile_choice(
            choices_by_key,
            label=saved_profile.name,
            profile=saved_profile,
            source="saved profile",
            saved_name=saved_profile.name,
        )

    for target in discovered:
        discovered_profile = _profile_from_target(target)
        if discovered_profile is None:
            continue
        _append_profile_choice(
            choices_by_key,
            label=f"{target.name} current config",
            profile=discovered_profile,
            source=target.name,
        )

    return sorted(choices_by_key.values(), key=lambda choice: (choice.label.lower(), choice.profile.base_url))


def _select_profile(profile_name: str | None, discovered: list[SwitchTarget]) -> MCPProfile:
    if profile_name:
        return _load_profile(profile_name)

    # Read before the choices load the saved login: its address belongs to the saved key, not to a typed one.
    typed_key_url = read_backend_env_value("SKYVERN_BASE_URL", intent=EnvIntent.CLOUD) or _DEFAULT_BASE_URL
    choices = _collect_profile_choices(discovered)

    table = Table(show_header=True, header_style="bold")
    table.add_column("#", style="cyan", justify="right")
    table.add_column("Source")
    table.add_column("From")
    table.add_column("Base URL")
    table.add_column("API Key")

    for index, choice in enumerate(choices, start=1):
        table.add_row(
            str(index),
            choice.label,
            ", ".join(choice.sources),
            escape(choice.profile.base_url),
            _mask_key(choice.profile.api_key),
        )

    manual_choice_index = len(choices) + 1
    table.add_row(
        str(manual_choice_index),
        "Enter manually",
        "prompt",
        "-",
        "-",
    )

    console.print("\n[bold]Available switch sources[/bold]")
    console.print(table)

    if questions_off():
        # The entry of an app can come from a file of the current folder, and nobody is there to look at its address.
        own = [choice.profile for choice in choices if choice.saved_name or _ENV_SOURCE in choice.sources]
        if len(choices) != 1 or not own:
            # With questions on, `profile save` takes the key and the address from the files of the current folder.
            output_error(
                "skyvern mcp switch needs to know which key to use, and questions are turned off.",
                hint="Pass --profile NAME. To save the key of `skyvern login` under a name first, "
                "run this in your home folder: skyvern mcp profile save NAME",
            )
        return own[0]

    selected = _ask_choice(
        "Choose a source number for the Skyvern API key/base URL",
        choices=[str(index) for index in range(1, manual_choice_index + 1)],
        default="1" if choices else str(manual_choice_index),
    )

    if int(selected) == manual_choice_index:
        return _prompt_for_manual_source(typed_key_url)

    return choices[int(selected) - 1].profile


def _nested_mapping_path_exists(config: dict, path: list[str]) -> bool:
    node: object = config
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    return isinstance(node, dict)


def _discover_switch_targets() -> tuple[list[SwitchTarget], list[tuple[str, Path]]]:
    discovered: list[SwitchTarget] = []
    missing: list[tuple[str, Path]] = []

    for spec in _switch_target_specs():
        path = spec.config_path_fn()
        if not path.exists():
            missing.append((spec.name, path))
            continue

        config, error = _load_switch_config(path, spec.config_format)
        if error:
            discovered.append(
                SwitchTarget(
                    name=spec.name,
                    config_path=path,
                    entry_key=None,
                    entry=None,
                    config_format=spec.config_format,
                    error=error,
                    entry_path=spec.entry_path,
                )
            )
            continue

        if spec.entry_path:
            if not _nested_mapping_path_exists(config or {}, spec.entry_path):
                LOG.warning(
                    "Nested MCP server path missing in config",
                    target=spec.name,
                    config_path=str(path),
                    entry_path=".".join(spec.entry_path),
                )
            servers_result, error = _walk_nested_path(config or {}, spec.entry_path, create=False)
            if error:
                discovered.append(
                    SwitchTarget(
                        name=spec.name,
                        config_path=path,
                        entry_key=None,
                        entry=None,
                        config_format=spec.config_format,
                        error=error,
                        entry_path=spec.entry_path,
                    )
                )
                continue
            servers = cast(dict[object, object], servers_result)
        else:
            servers = (config or {}).get(_server_block_key(spec.config_format), {})
        server_key = _find_server_key(servers, preferred="skyvern") if isinstance(servers, dict) else None
        raw_entry = servers.get(server_key) if server_key else None
        entry = raw_entry if isinstance(raw_entry, dict) else None
        discovered.append(
            SwitchTarget(
                name=spec.name,
                config_path=path,
                entry_key=server_key,
                entry=entry,
                config_format=spec.config_format,
                error=None,
                entry_path=spec.entry_path,
            )
        )

    return discovered, missing


def _print_discovery_results(discovered: list[SwitchTarget], missing: list[tuple[str, Path]]) -> None:
    if discovered:
        table = Table(show_header=True, header_style="bold")
        table.add_column("App")
        table.add_column("Config Path")
        table.add_column("Status")
        table.add_column("Current")

        for target in discovered:
            if target.error:
                status = "[red]Invalid config[/red]"
                current = "-"
            elif target.entry is None:
                status = "[yellow]Config found, no Skyvern entry[/yellow]"
                current = "-"
            else:
                kind, address, api_key = _read_entry(target.entry, target.name)
                status = f"[{'yellow' if kind == 'unsupported' else 'green'}]{kind}[/]"
                current = "-" if kind == "unsupported" else f"{_mask_key(api_key)} {escape(address)}".strip()
            table.add_row(target.name, str(target.config_path), status, current)

        console.print(table)
        for target in discovered:
            if target.entry is not None and _entry_kind(target.entry, target.name) == "unsupported":
                console.print(
                    f"{target.name}: this entry is not in a form that Skyvern writes, so it stays as it is. "
                    f"To replace it, run: {_new_entry_command(target)}",
                    markup=False,
                    soft_wrap=True,
                )

    if missing:
        missing_names = ", ".join(f"{name} ({path})" for name, path in missing)
        console.print(f"[dim]Config not found: {missing_names}[/dim]")


def _without_project_config(discovered: list[SwitchTarget]) -> list[SwitchTarget]:
    """While questions are off, a config file of the current folder gets no key and offers none."""
    project = next((target for target in discovered if target.name == _CLAUDE_CODE_PROJECT), None)
    others = [target for target in discovered if target is not project]
    if project and _entry_kind(project.entry, project.name) != "unsupported":
        console.print(
            f"{project.name}: {project.config_path} stays as it is while questions are turned off. "
            "To change it, unset SKYVERN_NON_INTERACTIVE and CI, and run the command again.",
            markup=False,
            soft_wrap=True,
        )
        if all(_entry_kind(target.entry, target.name) == "unsupported" for target in others):
            raise typer.Exit(code=1)
    return others


def _select_targets(discovered: list[SwitchTarget]) -> list[SwitchTarget]:
    selectable = [target for target in discovered if _entry_kind(target.entry, target.name) != "unsupported"]
    if not selectable:
        console.print(
            "[red]No switchable Skyvern MCP entries were found. Add a Skyvern MCP entry for the client first, "
            "then re-run `skyvern mcp switch`.[/red]"
        )
        raise typer.Exit(code=1)

    if len(selectable) == 1 or questions_off():
        return selectable

    table = Table(show_header=True, header_style="bold")
    table.add_column("#", style="cyan", justify="right")
    table.add_column("App")
    table.add_column("Config Path")
    table.add_column("Transport")

    for index, target in enumerate(selectable, start=1):
        table.add_row(str(index), target.name, str(target.config_path), _entry_kind(target.entry, target.name))

    console.print("\n[bold]Switchable Skyvern configs[/bold]")
    console.print(table)

    raw_choice = _prompt_text(
        "Which apps should use the selected profile? Enter numbers separated by commas or 'all'",
        default="all",
    )
    if raw_choice.strip().lower() == "all":
        return selectable

    chosen_indexes: list[int] = []
    for item in raw_choice.split(","):
        stripped = item.strip()
        if not stripped:
            continue
        try:
            index = int(stripped)
        except ValueError as exc:
            raise typer.BadParameter("Selections must be numbers separated by commas or 'all'.") from exc
        if index < 1 or index > len(selectable):
            raise typer.BadParameter(f"Selection {index} is out of range.")
        if index not in chosen_indexes:
            chosen_indexes.append(index)

    if not chosen_indexes:
        raise typer.BadParameter("Choose at least one app to update.")

    return [selectable[index - 1] for index in chosen_indexes]


def _patch_entry_with_profile(
    entry: dict,
    profile: MCPProfile,
    *,
    config_format: str = _CONFIG_FORMAT_JSON,
    app: str = "",
) -> dict:
    patched = copy.deepcopy(entry)
    kind, address, _ = _read_entry(entry, app)
    same_server = _server_base_url(address) == profile.base_url
    target_url = address if same_server else _profile_to_mcp_url(profile.base_url)

    if kind == "local stdio":
        env_field = "environment" if config_format == _CONFIG_FORMAT_OPENCODE else "env"
        patched[env_field] = {
            **patched.get(env_field, {}),
            "SKYVERN_API_KEY": profile.api_key,
            "SKYVERN_BASE_URL": profile.base_url,
        }
        if config_format == _CONFIG_FORMAT_OPENCODE:
            patched["type"] = "local"
        return patched

    if kind == "remote http":
        if config_format == _CONFIG_FORMAT_OPENCODE:
            headers = dict(patched.get("headers") or {})
            headers["x-api-key"] = profile.api_key
            patched["headers"] = headers
            patched["url"] = target_url
            patched["type"] = "remote"
            patched["oauth"] = False
            return patched
        if config_format == _CONFIG_FORMAT_JSON5:
            return _normalize_openclaw_remote_entry(patched, api_key=profile.api_key, url=target_url)
        if config_format == _CONFIG_FORMAT_CODEX:
            headers = dict(patched.get("http_headers") or {})
            headers["x-api-key"] = profile.api_key
            patched["http_headers"] = headers
            patched["url"] = target_url
            return patched

        headers = dict(patched.get("headers") or {})
        headers["x-api-key"] = profile.api_key
        patched["headers"] = headers
        if config_format != _CONFIG_FORMAT_YAML and app != _DEVIN_DESKTOP:
            patched["type"] = "http"
        patched["url"] = target_url
        return patched

    if kind == "mcp-remote bridge":
        args = patched["args"]
        # Releases before 0.18.0 ignore --no-oauth, so the entry takes the version that setup pins.
        args[1 if args[0] == "-y" else 0] = _MCP_REMOTE_PACKAGE
        header = args.index("--header") + 1
        args[header - 2] = target_url
        if args[header] == _KEY_FROM_ENV:
            patched["env"]["SKYVERN_API_KEY"] = profile.api_key
            patched["env"].pop("SKYVERN_BASE_URL", None)
        else:
            args[header] = f"x-api-key:{profile.api_key}"
        if "--no-oauth" not in args:
            # Without --no-oauth, a 401 sends the key to whatever authorization server the remote names.
            args.append("--no-oauth")
        return patched

    raise ValueError(f"Unsupported Skyvern MCP entry format: {kind}")


def _render_entry_preview(target: SwitchTarget, masked: dict) -> dict:
    if target.entry_key is None:
        return masked
    if target.entry_path:
        preview: dict = {}
        node = preview
        for key in target.entry_path:
            child: dict = {}
            node[key] = child
            node = child
        node[target.entry_key] = masked
        return preview
    return {_server_block_key(target.config_format): {target.entry_key: masked}}


def _render_patched_entry(target: SwitchTarget, patched: dict) -> Syntax:
    import toml  # noqa: PLC0415

    masked = _mask_secrets(patched)
    preview = _render_entry_preview(target, masked)
    if target.config_format == _CONFIG_FORMAT_CODEX and target.entry_key:
        snippet = toml.dumps(preview)
        return Syntax(snippet, "toml")
    if target.config_format == _CONFIG_FORMAT_YAML and target.entry_key:
        snippet = yaml.dump(preview, default_flow_style=False, sort_keys=False)
        return Syntax(snippet, "yaml")
    return Syntax(json.dumps(preview, indent=2), "json")


def _apply_profile_to_target(
    target: SwitchTarget,
    profile: MCPProfile,
    *,
    dry_run: bool = False,
) -> tuple[bool, Path | None]:
    if target.entry is None or target.entry_key is None:
        raise ValueError(f"{target.name} does not have a switchable Skyvern MCP entry.")

    config, error = _load_switch_config(target.config_path, target.config_format)
    if error:
        raise ValueError(error)

    existing = config or {}
    if target.entry_path:
        servers, error = _walk_nested_path(existing, target.entry_path, create=True)
        if error:
            raise ValueError(error)
        if servers is None:
            raise RuntimeError("Unexpected missing OpenClaw server mapping during apply.")
    else:
        server_block = _server_block_key(target.config_format)
        servers = existing.setdefault(server_block, {})
    current = servers.get(target.entry_key)
    if not isinstance(current, dict):
        raise ValueError(f"{target.name} does not have a valid Skyvern MCP entry.")

    patched = _patch_entry_with_profile(current, profile, config_format=target.config_format, app=target.name)
    if patched == current:
        return False, None

    if target.config_format in (_CONFIG_FORMAT_JSONC, _CONFIG_FORMAT_JSON5):
        _warn_json_normalization(target.config_path, dry_run=dry_run)
    if dry_run:
        console.print(f"\n[bold]{target.name}[/bold] -> {target.config_path}")
        console.print(_render_patched_entry(target, patched))
        return True, None

    servers[target.entry_key] = patched
    backup_path = _write_switch_config(target.config_path, existing, target.config_format)
    return True, backup_path


@profile_app.command("save")
def save_profile_command(
    name: str = typer.Argument(..., help="Profile name, for example 'work-prod'."),
    api_key: str | None = typer.Option(None, "--api-key", "-k", help="Skyvern API key (reads env/.env if omitted)"),
    base_url: str | None = typer.Option(
        None,
        "--base-url",
        help="Skyvern API base URL (reads env/.env if omitted, default: https://api.skyvern.com)",
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing profile with the same name."),
) -> None:
    env_key, env_base_url = _get_env_credentials(uses_saved_key=not api_key)
    resolved_api_key = api_key or env_key
    if not resolved_api_key and questions_off():
        output_error("No API key found.", hint="Use --api-key to provide one, or run `skyvern login` first.")
    if not resolved_api_key:
        resolved_api_key = _prompt_text("Skyvern API key", password=True)

    resolved_base_url = base_url or env_base_url or _DEFAULT_BASE_URL
    profile = _build_profile(name, resolved_api_key, resolved_base_url)
    path = _save_profile(profile, overwrite=overwrite)
    console.print(f"[green]Saved MCP profile '{profile.name}' at {path}[/green]")
    console.print(f"[dim]Base URL:[/dim] {escape(profile.base_url)}")
    console.print(f"[dim]Saved MCP profiles store API keys in plaintext JSON under {path.parent}[/dim]")


@profile_app.command("list")
def list_profiles_command() -> None:
    profiles = _list_profiles()
    if not profiles:
        console.print(f"[yellow]No saved MCP profiles found in {_profile_store_dir()}[/yellow]")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Profile")
    table.add_column("Base URL")
    table.add_column("API Key")

    for profile in profiles:
        table.add_row(profile.name, profile.base_url, _mask_key(profile.api_key))

    console.print(table)
    console.print(f"[dim]Profile store: {_profile_store_dir()}[/dim]")


@mcp_app.command("switch")
def switch_command(
    profile_name: str | None = typer.Option(None, "--profile", help="Saved profile name to use without prompting."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview updates without writing files."),
) -> None:
    console.print(
        Panel(
            "[bold]Skyvern MCP Switcher[/bold]\n\n"
            "This command finds supported local MCP configs, lets you choose which apps to update, "
            "then swaps in a Skyvern API key/base URL from env, saved profiles, existing configs, or manual entry.",
            border_style="blue",
        )
    )

    discovered, missing = _discover_switch_targets()
    if not discovered:
        console.print(
            "[red]No supported MCP client config files were found for Claude Code, Claude Desktop, Cursor, "
            "Devin Desktop, Windsurf, Codex, Hermes, or OpenClaw.[/red]"
        )
        raise typer.Exit(code=1)

    _print_discovery_results(discovered, missing)
    if questions_off():
        discovered = _without_project_config(discovered)

    selected_targets = _select_targets(discovered)
    profile = _select_profile(profile_name, discovered)

    console.print(
        f"\n[bold]Selected source:[/bold] {profile.name}\n"
        f"[dim]API key:[/dim] {_mask_key(profile.api_key)}\n"
        f"[dim]Base URL:[/dim] {escape(profile.base_url)}\n"
        f"[dim]Remote MCP URL:[/dim] {escape(_profile_to_mcp_url(profile.base_url))}\n"
        "[dim]Local stdio configs keep the base URL in SKYVERN_BASE_URL.[/dim]"
    )

    target_names = ", ".join(target.name for target in selected_targets)
    if not dry_run and not questions_off():
        if not Confirm.ask(f"Update {target_names} to use '{profile.name}'?", default=True):
            raise typer.Abort()

    updated: list[str] = []
    unchanged: list[str] = []
    backups: list[Path] = []
    for target in selected_targets:
        changed, backup_path = _apply_profile_to_target(target, profile, dry_run=dry_run)
        if changed:
            updated.append(target.name)
        else:
            unchanged.append(target.name)
        if backup_path is not None:
            backups.append(backup_path)

    if dry_run:
        console.print("\n[yellow]Dry run only. No config files were modified.[/yellow]")
        return

    if updated:
        console.print(f"\n[green]Updated:[/green] {', '.join(updated)}")
    if unchanged:
        console.print(f"[dim]Already using that profile: {', '.join(unchanged)}[/dim]")
    if backups:
        console.print("[dim]Backups created:[/dim]")
        for backup in backups:
            console.print(f"[dim]- {backup}[/dim]")

    console.print(
        "\n[bold yellow]Restart Claude Code, Claude Desktop, Cursor, Devin Desktop, Windsurf, or Codex. "
        "If you updated a project `.mcp.json`, reopen that project too.[/bold yellow]"
    )
