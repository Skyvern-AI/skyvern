from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
import toml
from typer.testing import CliRunner

from skyvern.cli.mcp_commands import (
    MCPProfile,
    SwitchTarget,
    _apply_profile_to_target,
    _build_profile,
    _discover_switch_targets,
    _entry_kind,
    _list_profiles,
    _patch_entry_with_profile,
    _profile_from_target,
    _profile_to_mcp_url,
    _save_profile,
    mcp_app,
)

pytestmark = pytest.mark.usefixtures("isolated_user_config_dir")


def test_save_profile_and_list_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("skyvern.cli.mcp_commands._profile_store_dir", lambda: tmp_path)

    profile = _build_profile("Work Prod", "sk-test-1234567890", "https://api.skyvern.com/")
    saved_path = _save_profile(profile)

    assert saved_path.exists()
    assert _list_profiles() == [
        MCPProfile(name="Work Prod", api_key="sk-test-1234567890", base_url="https://api.skyvern.com")
    ]


def test_save_profile_command_sanitizes_prompted_api_key_and_warns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("skyvern.cli.mcp_commands._profile_store_dir", lambda: tmp_path)
    monkeypatch.setattr("skyvern.cli.mcp_commands._get_env_credentials", lambda **_: ("", ""))
    monkeypatch.setattr("skyvern.cli.mcp_commands.questions_off", lambda: False)
    monkeypatch.setattr("skyvern.cli.mcp_commands.Prompt.ask", lambda *args, **kwargs: "\x1b[Cprompt-key-1234567890")

    result = CliRunner().invoke(mcp_app, ["profile", "save", "Work Prod"])

    assert result.exit_code == 0
    saved = json.loads((tmp_path / "work-prod.json").read_text(encoding="utf-8"))
    assert saved["api_key"] == "prompt-key-1234567890"
    assert "plaintext JSON" in result.output


def test_save_profile_restricts_permissions_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permissions are not enforced on Windows in the same way.")

    monkeypatch.setattr("skyvern.cli.mcp_commands._profile_store_dir", lambda: tmp_path / "profiles")

    saved_path = _save_profile(_build_profile("Work Prod", "sk-test-1234567890", "https://api.skyvern.com"))

    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_path.parent.stat().st_mode) == 0o700


def test_apply_profile_to_target_updates_local_entry_and_creates_backup(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp.json"
    original_config = {
        "mcpServers": {
            "Skyvern": {
                "command": "/opt/homebrew/bin/python3.11",
                "args": ["-m", "skyvern", "run", "mcp", "--scope", "operate"],
                "env": {
                    "SKYVERN_BASE_URL": "http://localhost:8000",
                    "SKYVERN_API_KEY": "old-key",
                    "OTHER": "keep-me",
                },
            }
        }
    }
    config_path.write_text(json.dumps(original_config, indent=2) + "\n", encoding="utf-8")

    target = SwitchTarget(
        name="Cursor",
        config_path=config_path,
        entry_key="Skyvern",
        entry=original_config["mcpServers"]["Skyvern"],
    )
    profile = _build_profile("Prod", "new-key-1234567890", "https://api.skyvern.com")

    changed, backup_path = _apply_profile_to_target(target, profile)

    assert changed is True
    assert backup_path is not None
    assert backup_path.exists()

    written = json.loads(config_path.read_text(encoding="utf-8"))
    written_entry = written["mcpServers"]["Skyvern"]
    assert written_entry["command"] == "/opt/homebrew/bin/python3.11"
    assert written_entry["args"] == ["-m", "skyvern", "run", "mcp", "--scope", "operate"]
    assert written_entry["env"]["SKYVERN_API_KEY"] == "new-key-1234567890"
    assert written_entry["env"]["SKYVERN_BASE_URL"] == "https://api.skyvern.com"
    assert written_entry["env"]["OTHER"] == "keep-me"

    backup = json.loads(backup_path.read_text(encoding="utf-8"))
    assert backup["mcpServers"]["Skyvern"]["env"]["SKYVERN_API_KEY"] == "old-key"


@pytest.mark.parametrize("package", [["mcp-remote"], ["mcp-remote@0.19.0"], ["-y", "mcp-remote@0.19.0"]])
def test_patch_entry_with_profile_updates_mcp_remote_bridge(package: list[str]) -> None:
    """Catches a switch that leaves the old address in an entry that starts with -y."""
    profile = _build_profile("Cloud Alt", "new-key-1234567890", "https://alt.skyvern.example")
    entry = {
        "command": "npx",
        "args": [
            *package,
            "https://api.skyvern.com/mcp/",
            "--header",
            "x-api-key:old-key",
            "--transport",
            "stdio",
        ],
    }

    patched = _patch_entry_with_profile(entry, profile, config_format="json5")

    assert _entry_kind(entry) == "mcp-remote bridge"
    assert patched["args"][: len(package) + 1] == [
        *package[:-1],
        "mcp-remote@0.19.0",
        "https://alt.skyvern.example/mcp/",
    ]
    assert patched["args"].count("--header") == 1
    assert "x-api-key:new-key-1234567890" in patched["args"]
    assert "x-api-key:old-key" not in patched["args"]


@pytest.mark.parametrize(
    ("app", "header", "env", "source_key", "new_header", "new_env"),
    [
        (
            "Cursor",
            "x-api-key:old-key",
            {"DEBUG": "1", "SKYVERN_API_KEY": "do-not-touch"},
            "old-key",
            "x-api-key:new-key-1234567890",
            {"DEBUG": "1", "SKYVERN_API_KEY": "do-not-touch"},
        ),
        (
            "Claude Desktop",
            "x-api-key:${SKYVERN_API_KEY}",
            {"SKYVERN_API_KEY": "env-key"},
            "env-key",
            "x-api-key:${SKYVERN_API_KEY}",
            {"SKYVERN_API_KEY": "new-key-1234567890"},
        ),
        (
            "Claude Desktop",
            "x-api-key:${SKYVERN_API_KEY}",
            {"SKYVERN_API_KEY": "key-of-another-server", "SKYVERN_BASE_URL": "https://older.skyvern.example"},
            None,
            "x-api-key:${SKYVERN_API_KEY}",
            {"SKYVERN_API_KEY": "new-key-1234567890"},
        ),
    ],
)
def test_patch_entry_with_profile_updates_mcp_remote_bridge_even_with_env(
    app: str, header: str, env: dict, source_key: str | None, new_header: str, new_env: dict
) -> None:
    """Catches a switch that reads or writes the key in another place than the one that mcp-remote sends."""
    profile = _build_profile("Cloud Alt", "new-key-1234567890", "https://alt.skyvern.example")
    entry = {
        "command": "npx",
        "args": ["-y", "mcp-remote@0.17.5", "https://api.skyvern.com/mcp/", "--header", header],
        "env": env,
    }

    source = _profile_from_target(SwitchTarget(app, Path("config.json"), "Skyvern", entry))
    patched = _patch_entry_with_profile(entry, profile, app=app)

    assert (source and (source.api_key, source.base_url)) == (source_key and (source_key, "https://api.skyvern.com"))
    assert patched["args"] == [
        "-y",
        "mcp-remote@0.19.0",
        "https://alt.skyvern.example/mcp/",
        "--header",
        new_header,
        "--no-oauth",
    ]
    assert patched["env"] == new_env


@pytest.mark.parametrize(
    ("kind", "app", "entry"),
    [
        (
            "local stdio",
            "OpenCode",
            {
                "type": "local",
                "command": [sys.executable, "-m", "skyvern", "run", "mcp"],
                "environment": {"SKYVERN_BASE_URL": "http://localhost:8000", "SKYVERN_API_KEY": "old-key"},
            },
        ),
        (
            "unsupported",
            "Codex",
            {"url": "https://api.skyvern.com/mcp/", "env_http_headers": {"x-api-key": "SKYVERN_API_KEY"}},
        ),
        ("unsupported", "Cursor", {"url": "https://api.skyvern.com/mcp/", "headers": {"X-API-Key": "old-key"}}),
        (
            "unsupported",
            "Claude Code (global)",
            {
                "command": "npx",
                "args": [
                    "-y",
                    "mcp-remote",
                    "https://api.skyvern.com/mcp/",
                    "--header",
                    "x-api-key:${SKYVERN_API_KEY}",
                ],
                "env": {"SKYVERN_API_KEY": "not-the-key-that-the-app-sends"},
            },
        ),
    ],
)
def test_entry_kind_names_only_the_forms_that_we_write(kind: str, app: str, entry: dict) -> None:
    """Catches a switch that changes an entry although it cannot replace the key that the app sends."""
    assert _entry_kind(entry, app) == kind


def test_profile_to_mcp_url_normalizes_user_base_url() -> None:
    assert _profile_to_mcp_url("https://api.skyvern.com") == "https://api.skyvern.com/mcp/"
    assert _profile_to_mcp_url("https://api.skyvern.com/") == "https://api.skyvern.com/mcp/"
    assert _profile_to_mcp_url("https://api.skyvern.com/mcp/") == "https://api.skyvern.com/mcp/"
    assert _profile_to_mcp_url("https://api.skyvern.com/mcp/x/operate") == "https://api.skyvern.com/mcp/"


def test_apply_profile_to_target_updates_codex_entry_and_creates_backup(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        toml.dumps(
            {
                "model": "gpt-5.4",
                "mcp_servers": {
                    "skyvern": {
                        "url": "https://api.skyvern.com/mcp/",
                        "http_headers": {"x-api-key": "old-key"},
                        "startup_timeout_sec": 30,
                        "tool_timeout_sec": 120,
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    target = SwitchTarget(
        name="Codex",
        config_path=config_path,
        entry_key="skyvern",
        entry={
            "url": "https://api.skyvern.com/mcp/",
            "http_headers": {"x-api-key": "old-key"},
            "startup_timeout_sec": 30,
            "tool_timeout_sec": 120,
        },
        config_format="codex_toml",
    )
    profile = _build_profile("Prod", "new-key-1234567890", "https://alt.skyvern.example")

    changed, backup_path = _apply_profile_to_target(target, profile)

    assert changed is True
    assert backup_path is not None
    assert backup_path.exists()

    written = toml.loads(config_path.read_text(encoding="utf-8"))
    written_entry = written["mcp_servers"]["skyvern"]
    assert written_entry["url"] == "https://alt.skyvern.example/mcp/"
    assert written_entry["http_headers"]["x-api-key"] == "new-key-1234567890"
    assert written_entry["startup_timeout_sec"] == 30
    assert written_entry["tool_timeout_sec"] == 120

    backup = toml.loads(backup_path.read_text(encoding="utf-8"))
    assert backup["mcp_servers"]["skyvern"]["http_headers"]["x-api-key"] == "old-key"


def test_apply_profile_to_target_updates_opencode_local_jsonc_entry(tmp_path: Path) -> None:
    config_path = tmp_path / "opencode.json"
    config_path.write_text(
        f"""
{{
  // OpenCode allows JSONC.
  "mcp": {{
    "skyvern": {{
      "type": "local",
      "command": {json.dumps([sys.executable, "-m", "skyvern", "run", "mcp"])},
      "environment": {{
        "SKYVERN_BASE_URL": "http://localhost:8000",
        "SKYVERN_API_KEY": "old-key",
        "OTHER": "keep-me",
      }},
    }},
  }},
}}
""",
        encoding="utf-8",
    )
    entry = {
        "type": "local",
        "command": [sys.executable, "-m", "skyvern", "run", "mcp"],
        "environment": {
            "SKYVERN_BASE_URL": "http://localhost:8000",
            "SKYVERN_API_KEY": "old-key",
            "OTHER": "keep-me",
        },
    }
    target = SwitchTarget(
        name="OpenCode",
        config_path=config_path,
        entry_key="skyvern",
        entry=entry,
        config_format="opencode",
        entry_path=["mcp"],
    )
    profile = _build_profile("Prod", "new-key-1234567890", "https://alt.skyvern.example")

    changed, backup_path = _apply_profile_to_target(target, profile)

    assert changed is True
    assert backup_path is not None
    written = json.loads(config_path.read_text(encoding="utf-8"))
    written_entry = written["mcp"]["skyvern"]
    assert written_entry["type"] == "local"
    assert written_entry["command"] == [sys.executable, "-m", "skyvern", "run", "mcp"]
    assert written_entry["environment"]["SKYVERN_API_KEY"] == "new-key-1234567890"
    assert written_entry["environment"]["SKYVERN_BASE_URL"] == "https://alt.skyvern.example"
    assert written_entry["environment"]["OTHER"] == "keep-me"
    assert "env" not in written_entry


@pytest.mark.parametrize(
    ("url", "base_url", "new_url"),
    [
        ("https://api.skyvern.com/mcp/", "https://alt.skyvern.example", "https://alt.skyvern.example/mcp/"),
        ("https://api.skyvern.com/mcp/x/operate", "https://api.skyvern.com", "https://api.skyvern.com/mcp/x/operate"),
    ],
)
def test_patch_entry_with_profile_preserves_openclaw_transport_and_extras(
    url: str, base_url: str, new_url: str
) -> None:
    """Catches a switch to a new key for the same server that drops the scope from the address."""
    profile = _build_profile("Prod", "new-key-1234567890", base_url)
    entry = {
        "url": url,
        "transport": "streamable-http",
        "headers": {"x-api-key": "old-key"},
        "connectionTimeoutMs": 120000,
    }

    patched = _patch_entry_with_profile(entry, profile, config_format="json5")

    assert patched["url"] == new_url
    assert patched["transport"] == "streamable-http"
    assert patched["headers"]["x-api-key"] == "new-key-1234567890"
    assert patched["connectionTimeoutMs"] == 120000
    assert "type" not in patched


def test_patch_entry_with_profile_repairs_openclaw_remote_shape_without_transport() -> None:
    profile = _build_profile("Prod", "new-key-1234567890", "https://alt.skyvern.example")
    entry = {
        "type": "http",
        "url": "https://api.skyvern.com/mcp/",
        "headers": {"x-api-key": "old-key"},
        "connectionTimeoutMs": 120000,
    }

    patched = _patch_entry_with_profile(entry, profile, config_format="json5")

    assert patched["url"] == "https://alt.skyvern.example/mcp/"
    assert patched["transport"] == "streamable-http"
    assert patched["headers"]["x-api-key"] == "new-key-1234567890"
    assert patched["connectionTimeoutMs"] == 120000
    assert "type" not in patched
    assert "http_headers" not in patched


def test_apply_profile_to_target_updates_openclaw_entry_and_creates_backup(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "skyvern": {
                            "url": "https://api.skyvern.com/mcp/",
                            "transport": "streamable-http",
                            "headers": {"x-api-key": "old-key"},
                            "connectionTimeoutMs": 120000,
                        }
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    target = SwitchTarget(
        name="OpenClaw",
        config_path=config_path,
        entry_key="skyvern",
        entry={
            "url": "https://api.skyvern.com/mcp/",
            "transport": "streamable-http",
            "headers": {"x-api-key": "old-key"},
            "connectionTimeoutMs": 120000,
        },
        config_format="json5",
        entry_path=["mcp", "servers"],
    )
    profile = _build_profile("Prod", "new-key-1234567890", "https://alt.skyvern.example")

    changed, backup_path = _apply_profile_to_target(target, profile)

    assert changed is True
    assert backup_path is not None
    assert backup_path.exists()

    written = json.loads(config_path.read_text(encoding="utf-8"))
    entry = written["mcp"]["servers"]["skyvern"]
    assert entry["url"] == "https://alt.skyvern.example/mcp/"
    assert entry["transport"] == "streamable-http"
    assert entry["headers"]["x-api-key"] == "new-key-1234567890"
    assert entry["connectionTimeoutMs"] == 120000

    backup = json.loads(backup_path.read_text(encoding="utf-8"))
    assert backup["mcp"]["servers"]["skyvern"]["headers"]["x-api-key"] == "old-key"


def test_apply_profile_to_target_repairs_openclaw_remote_shape_without_transport(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "skyvern": {
                            "type": "http",
                            "url": "https://api.skyvern.com/mcp/",
                            "headers": {"x-api-key": "old-key"},
                            "connectionTimeoutMs": 120000,
                        }
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    target = SwitchTarget(
        name="OpenClaw",
        config_path=config_path,
        entry_key="skyvern",
        entry={
            "type": "http",
            "url": "https://api.skyvern.com/mcp/",
            "headers": {"x-api-key": "old-key"},
            "connectionTimeoutMs": 120000,
        },
        config_format="json5",
        entry_path=["mcp", "servers"],
    )
    profile = _build_profile("Prod", "new-key-1234567890", "https://alt.skyvern.example")

    changed, backup_path = _apply_profile_to_target(target, profile)

    assert changed is True
    assert backup_path is not None
    written = json.loads(config_path.read_text(encoding="utf-8"))
    entry = written["mcp"]["servers"]["skyvern"]
    assert entry["url"] == "https://alt.skyvern.example/mcp/"
    assert entry["transport"] == "streamable-http"
    assert entry["headers"]["x-api-key"] == "new-key-1234567890"
    assert entry["connectionTimeoutMs"] == 120000
    assert "type" not in entry


def test_switch_uses_env_candidate_without_saved_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "mcp.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "Skyvern": {
                        "command": "skyvern",
                        "args": ["run", "mcp"],
                        "env": {
                            "SKYVERN_BASE_URL": "http://localhost:8000",
                            "SKYVERN_API_KEY": "old-key",
                        },
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    target = SwitchTarget(
        name="Cursor",
        config_path=config_path,
        entry_key="Skyvern",
        entry={
            "command": "skyvern",
            "args": ["run", "mcp"],
            "env": {
                "SKYVERN_BASE_URL": "http://localhost:8000",
                "SKYVERN_API_KEY": "old-key",
            },
        },
    )

    monkeypatch.setattr("skyvern.cli.mcp_commands._discover_switch_targets", lambda: ([target], []))
    monkeypatch.setattr(
        "skyvern.cli.mcp_commands._get_env_credentials",
        lambda: ("env-key-1234567890", "https://api.skyvern.com"),
    )
    monkeypatch.setattr("skyvern.cli.mcp_commands._profile_store_dir", lambda: tmp_path / "profiles")

    monkeypatch.setattr("skyvern.cli.mcp_commands.questions_off", lambda: False)
    result = CliRunner().invoke(mcp_app, ["switch"], input="1\ny\n")

    assert result.exit_code == 0
    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["mcpServers"]["Skyvern"]["env"]["SKYVERN_API_KEY"] == "env-key-1234567890"
    assert written["mcpServers"]["Skyvern"]["env"]["SKYVERN_BASE_URL"] == "https://api.skyvern.com"


def test_switch_manual_entry_does_not_prompt_for_profile_name_and_normalizes_remote_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "claude.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "Skyvern": {
                        "type": "http",
                        "url": "https://old.skyvern.example/mcp/",
                        "headers": {
                            "x-api-key": "old-key",
                        },
                    }
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    target = SwitchTarget(
        name="Claude Code (global)",
        config_path=config_path,
        entry_key="Skyvern",
        entry={
            "type": "http",
            "url": "https://old.skyvern.example/mcp/",
            "headers": {
                "x-api-key": "old-key",
            },
        },
    )

    monkeypatch.setattr("skyvern.cli.mcp_commands._discover_switch_targets", lambda: ([target], []))
    monkeypatch.setattr("skyvern.cli.mcp_commands._get_env_credentials", lambda: ("", "https://api.skyvern.com"))
    monkeypatch.setattr("skyvern.cli.mcp_commands._profile_store_dir", lambda: tmp_path / "profiles")
    prompt_calls: list[str] = []
    prompt_values = iter(
        [
            "2",
            "manual-key-1234567890",
            "https://alt.skyvern.example/mcp/",
        ]
    )

    def fake_prompt(prompt: str, *, default: str | None = None, password: bool = False) -> str:
        prompt_calls.append(prompt)
        return next(prompt_values)

    monkeypatch.setattr("skyvern.cli.mcp_commands._prompt_text", fake_prompt)
    monkeypatch.setattr("skyvern.cli.mcp_commands.questions_off", lambda: False)
    monkeypatch.setattr("skyvern.cli.mcp_commands.Confirm.ask", lambda *args, **kwargs: True)

    result = CliRunner().invoke(mcp_app, ["switch"])

    assert result.exit_code == 0
    assert "Available switch sources" in result.output
    assert "Available switch profiles" not in result.output
    assert "Selected source:" in result.output
    assert "Remote MCP URL:" in result.output
    assert "Profile name" not in prompt_calls

    written = json.loads(config_path.read_text(encoding="utf-8"))
    entry = written["mcpServers"]["Skyvern"]
    assert entry["headers"]["x-api-key"] == "manual-key-1234567890"
    assert entry["url"] == "https://alt.skyvern.example/mcp/"


def test_discover_switch_targets_finds_claude_code_and_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_config = tmp_path / ".claude.json"
    global_config.write_text(
        json.dumps({"mcpServers": {"skyvern": {"type": "http", "url": "https://api.skyvern.com/mcp/"}}}) + "\n",
        encoding="utf-8",
    )
    project_config = tmp_path / ".mcp.json"
    project_config.write_text(
        json.dumps({"mcpServers": {"Skyvern": {"command": "skyvern", "args": ["run", "mcp"], "env": {}}}}) + "\n",
        encoding="utf-8",
    )
    codex_config = tmp_path / "config.toml"
    codex_config.write_text(
        toml.dumps({"mcp_servers": {"skyvern": {"url": "https://api.skyvern.com/mcp/"}}}) + "\n",
        encoding="utf-8",
    )
    openclaw_config = tmp_path / "openclaw.json"
    openclaw_config.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "skyvern": {
                            "url": "https://api.skyvern.com/mcp/",
                            "transport": "streamable-http",
                        }
                    }
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("skyvern.cli.mcp_commands._claude_code_global_config_path", lambda: global_config)
    monkeypatch.setattr("skyvern.cli.mcp_commands._claude_code_project_config_path", lambda: project_config)
    monkeypatch.setattr(
        "skyvern.cli.mcp_commands._claude_desktop_config_path", lambda: tmp_path / "missing-claude.json"
    )
    monkeypatch.setattr("skyvern.cli.mcp_commands._cursor_config_path", lambda: tmp_path / "missing-cursor.json")
    monkeypatch.setattr("skyvern.cli.mcp_commands._devin_config_path", lambda: tmp_path / "missing-devin.json")
    monkeypatch.setattr("skyvern.cli.mcp_commands._windsurf_config_path", lambda: tmp_path / "missing-windsurf.json")
    monkeypatch.setattr("skyvern.cli.mcp_commands._codex_config_path", lambda: codex_config)
    monkeypatch.setattr("skyvern.cli.mcp_commands._openclaw_config_path", lambda: openclaw_config)
    monkeypatch.setattr("skyvern.cli.mcp_commands._hermes_config_path", lambda: tmp_path / "missing-hermes.yaml")
    monkeypatch.setattr("skyvern.cli.mcp_commands._opencode_config_path", lambda: tmp_path / "missing-hermes.json")

    discovered, missing = _discover_switch_targets()

    discovered_by_name = {target.name: target for target in discovered}
    assert "Claude Code (global)" in discovered_by_name
    assert "Claude Code (project)" in discovered_by_name
    assert "Codex" in discovered_by_name
    assert "OpenClaw" in discovered_by_name
    assert discovered_by_name["Codex"].config_format == "codex_toml"
    assert discovered_by_name["Codex"].entry_key == "skyvern"
    assert discovered_by_name["OpenClaw"].entry_key == "skyvern"
    assert discovered_by_name["OpenClaw"].entry_path == ["mcp", "servers"]
    assert {name for name, _ in missing} == {
        "Claude Desktop",
        "Cursor",
        "Devin Desktop",
        "Windsurf",
        "OpenCode",
        "Hermes",
    }
