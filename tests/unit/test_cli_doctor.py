from __future__ import annotations

from pathlib import Path

import pytest

from skyvern.cli import doctor


def _prepare_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    frontend = tmp_path / "skyvern-frontend"
    frontend.mkdir()
    (frontend / ".env.example").write_text("VITE_SKYVERN_API_KEY=YOUR_API_KEY\n")
    return tmp_path


def _write_legacy_secret(tmp_path: Path, body: str) -> Path:
    legacy = tmp_path / ".streamlit" / "secrets.toml"
    legacy.parent.mkdir()
    legacy.write_text(body)
    return legacy


def test_legacy_streamlit_fix_preserves_unparseable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_workspace(tmp_path, monkeypatch)
    legacy = _write_legacy_secret(tmp_path, '[general]\nnot_cred = "keep-me"\n')

    result = doctor._check_legacy_streamlit_secrets()

    assert result.status == "warn"
    assert "no cred value" in result.detail
    assert doctor._fix_legacy_streamlit_secrets() is False
    assert legacy.exists()


def test_legacy_streamlit_fix_migrates_only_parseable_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_workspace(tmp_path, monkeypatch)
    legacy = _write_legacy_secret(tmp_path, '[general]\ncred = "legacy-key"\n')

    result = doctor._check_legacy_streamlit_secrets()

    assert result.status == "warn"
    assert "backend .env is missing" in result.detail
    assert doctor._fix_legacy_streamlit_secrets() is True
    assert not legacy.exists()
    assert "SKYVERN_API_KEY=legacy-key" in (tmp_path / ".env").read_text()
    assert "VITE_SKYVERN_API_KEY=legacy-key" in (tmp_path / "skyvern-frontend" / ".env").read_text()


@pytest.mark.parametrize(
    ("file_values", "runtime_values", "expected_key", "expected_model", "expected_status"),
    [
        ({}, {}, None, None, "ok"),
        ({"LLM_KEY": ""}, {}, None, None, "warn"),
        ({"LLM_KEY": "PRIMARY"}, {}, "LLM_KEY", "PRIMARY", "ok"),
        ({"EMBER_LLM_KEY": "EMBER"}, {}, "EMBER_LLM_KEY", "EMBER", "ok"),
        ({"EMBER_LITE_LLM_KEY": "SAFETY"}, {}, "EMBER_LITE_LLM_KEY", "SAFETY", "ok"),
        (
            {"WORKFLOW_COPILOT_LITE_LLM_KEY": "LEGACY"},
            {},
            "WORKFLOW_COPILOT_LITE_LLM_KEY",
            "LEGACY",
            "ok",
        ),
        (
            {"EMBER_LITE_LLM_KEY": "NEW", "WORKFLOW_COPILOT_LITE_LLM_KEY": "OLD"},
            {},
            "EMBER_LITE_LLM_KEY",
            "NEW",
            "ok",
        ),
        (
            {"EMBER_LITE_LLM_KEY": "SAVED"},
            {"EMBER_LITE_LLM_KEY": "RUNTIME"},
            "EMBER_LITE_LLM_KEY",
            "RUNTIME",
            "ok",
        ),
        (
            {"EMBER_LITE_LLM_KEY": "SAVED"},
            {"WORKFLOW_COPILOT_LITE_LLM_KEY": "RUNTIME"},
            "WORKFLOW_COPILOT_LITE_LLM_KEY",
            "RUNTIME",
            "ok",
        ),
        (
            {
                "EMBER_LITE_LLM_KEY": "",
                "WORKFLOW_COPILOT_LITE_LLM_KEY": "OLD",
                "LLM_KEY": "PRIMARY",
            },
            {},
            "LLM_KEY",
            "PRIMARY",
            "ok",
        ),
        (
            {"LLM_KEY": "PRIMARY"},
            {"EMBER_LITE_LLM_KEY": "", "WORKFLOW_COPILOT_LITE_LLM_KEY": "OLD"},
            "LLM_KEY",
            "PRIMARY",
            "ok",
        ),
        ({"LLM_KEY": "", "SECONDARY_LLM_KEY": "SECONDARY"}, {}, None, None, "warn"),
        (
            {"WORKFLOW_COPILOT_LLM_KEY": "LEGACY_MAIN"},
            {},
            "WORKFLOW_COPILOT_LLM_KEY",
            "LEGACY_MAIN",
            "ok",
        ),
    ],
)
def test_ember_safety_check_reports_override_or_inheritance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file_values: dict[str, str],
    runtime_values: dict[str, str],
    expected_key: str | None,
    expected_model: str | None,
    expected_status: str,
) -> None:
    env_path = tmp_path / "backend.env"
    env_path.write_text("".join(f"{key}={value}\n" for key, value in file_values.items()))
    monkeypatch.setattr("skyvern.utils.env_paths.resolve_backend_env_path", lambda: env_path)
    for model_key in (
        "EMBER_LITE_LLM_KEY",
        "WORKFLOW_COPILOT_LITE_LLM_KEY",
        "EMBER_LLM_KEY",
        "WORKFLOW_COPILOT_LLM_KEY",
        "LLM_KEY",
        "SECONDARY_LLM_KEY",
    ):
        monkeypatch.delenv(model_key, raising=False)
    for model_key, model in runtime_values.items():
        monkeypatch.setenv(model_key, model)

    result = doctor._check_ember_safety_config()

    assert doctor._check_ember_safety_config in doctor._CHECKS
    assert result.status == expected_status
    if expected_key:
        assert f"{expected_key}={expected_model}" in result.detail
        if expected_key in ("LLM_KEY", "EMBER_LLM_KEY", "WORKFLOW_COPILOT_LLM_KEY"):
            assert "inherited" in result.detail
    elif expected_status == "warn":
        assert "PostHog override" in result.detail
        assert "LLM_KEY" in result.hint
        assert "optional" in result.hint
    else:
        assert "default main model" in result.detail
