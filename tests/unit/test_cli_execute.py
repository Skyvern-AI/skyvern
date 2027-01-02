import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from skyvern.cli.commands import _output, browser
from skyvern.cli.core.browser_ops import MAX_EXECUTE_STEPS
from skyvern.cli.core.result import BrowserContext
from skyvern.cli.mcp_tools import browser as tools


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "prepare_cli_runtime", MagicMock())
    monkeypatch.setattr(browser, "load_state", lambda: None)
    monkeypatch.setattr(_output, "capture_cli_tool_call", MagicMock())
    monkeypatch.setattr(tools, "observe_v2_enabled", lambda: False)
    monkeypatch.setattr(tools, "enqueue_action_event", MagicMock())
    page = MagicMock(url="https://example.org")
    monkeypatch.setattr(tools, "get_page", AsyncMock(return_value=(page, BrowserContext(mode="local"))))


def test_execute_file_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = tmp_path / "steps.json"
    steps.write_text('[{"tool":"click","params":{"selector":"#open"}},{"tool":"wait","params":{"selector":"#ready"}}]')
    calls: list[str] = []

    async def action(selector: str, session_id: str, cdp_url: str | None) -> dict:
        assert session_id == "pbs_123" and cdp_url is None
        calls.append(selector)
        return {"ok": True, "data": {"sdk_equivalent": "secret"}}

    monkeypatch.setattr(tools, "skyvern_click", action)
    monkeypatch.setattr(tools, "skyvern_wait", action)
    result = CliRunner().invoke(browser.browser_app, ["execute", str(steps), "--session", "pbs_123", "--json"])
    assert result.exit_code == 0, result.output
    assert "secret" not in result.output
    assert calls == ["#open", "#ready"]
    assert json.loads(result.stdout)["data"]["steps_completed"] == 2


def test_execute_stdin_stops_at_first_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = AsyncMock(return_value={"ok": True, "data": {"sdk_equivalent": "secret", "text_length": 6}})
    click = AsyncMock(return_value={"ok": False, "error": {"code": "ACTION_FAILED", "message": "secret"}})
    monkeypatch.setattr(tools, "skyvern_type", typed)
    monkeypatch.setattr(tools, "skyvern_click", click)
    steps = [{"tool": "type", "params": {"selector": "#name", "text": "secret"}}, {"tool": "click"}, {"tool": "click"}]
    result = CliRunner().invoke(
        browser.browser_app, ["execute", "-", "--cdp", "ws://local", "--json"], input=json.dumps(steps)
    )
    assert result.exit_code == 1
    assert "secret" not in result.output
    parsed = json.loads(result.stdout)
    assert not parsed["ok"] and parsed["data"]["error_step"] == 1
    assert [r["ok"] for r in parsed["data"]["results"]] == [True, False]
    typed.assert_awaited_once_with(selector="#name", text="secret", session_id=None, cdp_url="ws://local")
    click.assert_awaited_once()


@pytest.mark.parametrize(
    "raw",
    [
        "bad secret",
        "{}",
        "[]",
        '[{"tool":"click"},{"tool":"secret"}]',
        '[{"tool":"click"},{"tool":"wait","params":[]}]',
        json.dumps([{"tool": "click"}] * (MAX_EXECUTE_STEPS + 1)),
    ],
)
def test_execute_rejects_bad_input_before_connecting(raw: str) -> None:
    result = CliRunner().invoke(browser.browser_app, ["execute", "-", "--cdp", "ws://local", "--json"], input=raw)
    assert result.exit_code == 1
    assert "secret" not in result.output
    assert not json.loads(result.stdout)["ok"]
    tools.get_page.assert_not_awaited()


def test_execute_rejects_conflicting_connections() -> None:
    result = CliRunner().invoke(
        browser.browser_app,
        ["execute", "-", "--cdp", "ws://local", "--session", "pbs_123", "--json"],
        input='[{"tool":"click"}]',
    )
    assert result.exit_code == 1
    assert not json.loads(result.stdout)["ok"]
    tools.get_page.assert_not_awaited()


def test_execute_cannot_fall_back_to_main_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    state = browser.CLIState(session_id="pbs_123", frame_index=1)
    monkeypatch.setattr(browser, "load_state", lambda: state)
    frame = AsyncMock(return_value={"ok": False})
    monkeypatch.setattr(browser, "tool_frame_switch", frame)
    result = CliRunner().invoke(browser.browser_app, ["execute", "-", "--json"], input='[{"tool":"click"}]')
    assert result.exit_code == 1
    assert not json.loads(result.stdout)["ok"]
    frame.assert_awaited_once_with(selector=None, name=None, index=1, session_id="pbs_123", cdp_url=None)
    tools.get_page.assert_not_awaited()


def test_execute_keeps_completed_actions_if_observation_was_superseded(monkeypatch: pytest.MonkeyPatch) -> None:
    result = {
        "ok": False,
        "action": "skyvern_execute",
        "data": {
            "steps_completed": 2,
            "steps_total": 2,
            "error_step": None,
            "results": [
                {"step": 0, "tool": "click", "ok": True, "wall_ms": 4, "data": {"sdk_equivalent": "secret"}},
                {"step": 1, "tool": "observe", "ok": True, "wall_ms": 3},
            ],
        },
        "error": {"message": "Observe snapshot was superseded"},
    }
    monkeypatch.setattr(browser, "tool_execute", AsyncMock(return_value=result))
    response = CliRunner().invoke(
        browser.browser_app,
        ["execute", "-", "--cdp", "ws://local", "--json"],
        input='[{"tool":"click","params":{"selector":"#save"}},{"tool":"observe"}]',
    )
    assert response.exit_code == 1 and "secret" not in response.output
    receipt = json.loads(response.stdout)
    assert receipt["data"]["error_step"] is None
    assert [step["ok"] for step in receipt["data"]["results"]] == [True, True]
    assert "retry" in receipt["error"]["hint"]
