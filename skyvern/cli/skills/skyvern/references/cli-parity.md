# CLI and MCP Parity Summary

Common mappings:

- `skyvern browser navigate` -> `skyvern_navigate`
- `skyvern browser act` -> `skyvern_act`
- `skyvern browser extract` -> `skyvern_extract`
- `skyvern workflow run` -> `skyvern_workflow_run` (`--browser-profile-id` -> `browser_profile_id`)
- `skyvern workflow runs` -> `skyvern_workflow_run_list` (`--tag` -> `tags`, `--include-child-runs` -> `include_child_runs`)
- `skyvern browser session create` -> `skyvern_browser_session_create` (`--browser-profile-id`, `--browser-type`, `--extension`, `--generate-browser-profile` -> `browser_profile_id`, `browser_type`, `extensions`, `generate_browser_profile`)
- `skyvern credential list` -> `skyvern_credential_list`

Use CLI for local operator workflows and MCP tools for agent-driven integrations.

## Agent-Aware CLI

The CLI supports structured JSON output and non-interactive mode for AI agents:

| Feature | CLI flag | Env var |
|---------|----------|---------|
| Structured JSON output | `--json` on any command | - |
| Non-interactive mode | - | `SKYVERN_NON_INTERACTIVE=1` or `CI=true` |
| Skip confirmations | `--yes` or `--force` | - |
| Discover commands | `skyvern capabilities --json` | - |

All `--json` responses use the same envelope:
`{schema_version, ok, action, data, error, warnings, browser_context, artifacts, timing_ms}`
