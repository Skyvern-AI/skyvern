"""Tests for agent-aware CLI features: JSON envelope, TTY detection, capabilities."""

from __future__ import annotations

import io
import json
import os
from unittest.mock import patch

import pytest

from skyvern.cli.commands._output import (
    ENVELOPE_SCHEMA_VERSION,
    emit_tool_result,
    output,
    output_error,
    resolve_inline_or_file,
    run_tool,
)
from skyvern.cli.commands._tty import is_interactive, require_interactive_or_flag

# ---------------------------------------------------------------------------
# JSON envelope tests
# ---------------------------------------------------------------------------


class TestOutputEnvelope:
    def test_json_envelope_has_schema_version(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            output({"key": "value"}, action="test", json_mode=True)
        envelope = json.loads(buf.getvalue())
        assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
        assert envelope["ok"] is True
        assert envelope["action"] == "test"
        assert envelope["data"] == {"key": "value"}
        assert envelope["error"] is None

    def test_json_envelope_has_mcp_fields(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            output({"x": 1}, action="t", json_mode=True)
        envelope = json.loads(buf.getvalue())
        assert "warnings" in envelope
        assert envelope["warnings"] == []
        assert "browser_context" in envelope
        assert envelope["browser_context"] is None
        assert "artifacts" in envelope
        assert envelope["artifacts"] is None
        assert "timing_ms" in envelope
        assert envelope["timing_ms"] is None

    def test_json_error_envelope_has_schema_version(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf), pytest.raises(SystemExit) as exc_info:
            output_error("bad thing", hint="try again", json_mode=True)
        assert exc_info.value.code == 1
        envelope = json.loads(buf.getvalue())
        assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
        assert envelope["ok"] is False
        assert envelope["error"]["message"] == "bad thing"
        assert envelope["error"]["hint"] == "try again"

    def test_json_error_envelope_preserves_action(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf), pytest.raises(SystemExit) as exc_info:
            output_error("bad thing", hint="try again", action="tasks.list", json_mode=True)
        assert exc_info.value.code == 1
        envelope = json.loads(buf.getvalue())
        assert envelope["action"] == "tasks.list"


# ---------------------------------------------------------------------------
# emit_tool_result tests
# ---------------------------------------------------------------------------


class TestEmitToolResult:
    def test_preserves_mcp_result_shape(self):
        mcp_result = {
            "ok": True,
            "action": "credential_list",
            "data": [{"id": "cred_1"}],
            "error": None,
            "browser_context": {"session_id": "pbs_123"},
            "artifacts": [{"type": "screenshot"}],
            "timing_ms": 150,
        }
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            emit_tool_result(mcp_result.copy(), json_output=True)
        result = json.loads(buf.getvalue())
        assert result["browser_context"] == {"session_id": "pbs_123"}
        assert result["artifacts"] == [{"type": "screenshot"}]
        assert result["timing_ms"] == 150
        assert result["schema_version"] == ENVELOPE_SCHEMA_VERSION

    def test_adds_defaults_to_minimal_result(self):
        minimal = {"ok": True, "action": "test", "data": {}, "error": None}
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            emit_tool_result(minimal.copy(), json_output=True)
        result = json.loads(buf.getvalue())
        assert result["schema_version"] == ENVELOPE_SCHEMA_VERSION
        assert result["warnings"] == []

    def test_exits_on_not_ok(self):
        error_result = {"ok": False, "action": "fail", "data": None, "error": {"message": "oops"}}
        buf = io.StringIO()
        with patch("sys.stdout", buf), pytest.raises(SystemExit) as exc_info:
            emit_tool_result(error_result, json_output=True)
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# run_tool tests
# ---------------------------------------------------------------------------


class TestRunTool:
    def test_catches_exceptions(self):
        async def failing():
            raise RuntimeError("network error")

        buf = io.StringIO()
        with patch("sys.stdout", buf), pytest.raises(SystemExit):
            run_tool(failing, json_output=True, hint_on_exception="check connection")
        envelope = json.loads(buf.getvalue())
        assert envelope["ok"] is False
        assert "network error" in envelope["error"]["message"]


# ---------------------------------------------------------------------------
# resolve_inline_or_file tests
# ---------------------------------------------------------------------------


class TestResolveInlineOrFile:
    def test_reads_file(self, tmp_path):
        f = tmp_path / "data.txt"
        f.write_text("file content")
        assert resolve_inline_or_file(f"@{f}", param_name="test") == "file content"


# ---------------------------------------------------------------------------
# TTY detection tests
# ---------------------------------------------------------------------------


class TestIsInteractive:
    def test_returns_false_when_ci_true(self):
        with patch.dict(os.environ, {"CI": "true"}, clear=False):
            assert is_interactive() is False

    def test_returns_false_when_ci_one(self):
        with patch.dict(os.environ, {"CI": "1"}, clear=False):
            assert is_interactive() is False

    def test_returns_false_when_non_interactive_set(self):
        with patch.dict(os.environ, {"SKYVERN_NON_INTERACTIVE": "1"}, clear=False):
            assert is_interactive() is False

    def test_returns_false_when_stdin_not_tty(self):
        env = {k: v for k, v in os.environ.items() if k not in ("CI", "SKYVERN_NON_INTERACTIVE")}
        with patch.dict(os.environ, env, clear=True), patch("sys.stdin") as mock_stdin:
            mock_stdin.isatty.return_value = False
            assert is_interactive() is False


class TestRequireInteractiveOrFlag:
    def test_returns_flag_value_when_provided(self):
        assert require_interactive_or_flag("mypass", flag_name="password", message="Need password.") == "mypass"

    def test_returns_none_when_interactive(self):
        with patch("skyvern.cli.commands._tty.is_interactive", return_value=True):
            result = require_interactive_or_flag(None, flag_name="password", message="Need password.")
            assert result is None

    def test_exits_when_non_interactive_no_flag(self):
        with patch("skyvern.cli.commands._tty.is_interactive", return_value=False), pytest.raises(SystemExit):
            require_interactive_or_flag(None, flag_name="password", message="Need password.")


# ---------------------------------------------------------------------------
# Capabilities command tests
# ---------------------------------------------------------------------------


class TestCapabilities:
    def test_hidden_commands_excluded(self):
        import typer

        from skyvern.cli.commands import _walk_command_tree, cli_app

        click_app = typer.main.get_command(cli_app)
        tree = _walk_command_tree(click_app, max_depth=1)
        sub_names = [s["name"] for s in tree["subcommands"]]
        assert "signup" not in sub_names


# ---------------------------------------------------------------------------
# Regression: existing tests should still work after DRY consolidation
# ---------------------------------------------------------------------------
