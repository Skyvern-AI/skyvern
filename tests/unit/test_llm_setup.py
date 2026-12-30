from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from dotenv import dotenv_values

from skyvern.cli import llm_setup


@pytest.mark.parametrize("setting_name", ["EMBER_LITE_LLM_KEY", "WORKFLOW_COPILOT_LITE_LLM_KEY"])
@pytest.mark.parametrize(
    ("existing_model", "selected_model", "runtime_model"),
    [
        (None, None, None),
        ("", None, None),
        ("ALTERNATE_MODEL", None, None),
        ("CUSTOM_SAFETY_MODEL", None, None),
        ("ALTERNATE_MODEL", "PRIMARY_MODEL", None),
        (None, "ALTERNATE_MODEL", None),
        (None, None, "CUSTOM_RUNTIME_MODEL"),
        ("CUSTOM_FILE_MODEL", None, "CUSTOM_RUNTIME_MODEL"),
        ("CUSTOM_FILE_MODEL", None, ""),
        ("CUSTOM_FILE_MODEL", "inherit", None),
        ("", None, "CUSTOM_RUNTIME_MODEL"),
    ],
)
@pytest.mark.parametrize("use_default_env_path", [False, True])
def test_safety_setup_preserves_or_clears_an_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_model: str | None,
    selected_model: str | None,
    runtime_model: str | None,
    use_default_env_path: bool,
    setting_name: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    for model_key in ("EMBER_LITE_LLM_KEY", "WORKFLOW_COPILOT_LITE_LLM_KEY"):
        monkeypatch.delenv(model_key, raising=False)
    if runtime_model is not None:
        monkeypatch.setenv(setting_name, runtime_model)
    env_path = tmp_path / "config" / "backend.env"
    if existing_model is not None:
        env_path.parent.mkdir()
        env_path.write_text(f"{setting_name}='{existing_model}'\n")

    monkeypatch.setattr(llm_setup, "resolve_backend_env_path", lambda **_kwargs: env_path)
    monkeypatch.setattr(llm_setup, "console", MagicMock())
    prompts: list[dict[str, object]] = []

    def ask_model(_prompt: str, *, choices: list[str], default: str) -> str:
        prompts.append({"choices": choices, "default": default})
        return selected_model or default

    monkeypatch.setattr(llm_setup.Prompt, "ask", ask_model)
    with patch.dict(os.environ):
        llm_setup._configure_ember_safety_model(
            ["PRIMARY_MODEL", "ALTERNATE_MODEL"],
            "PRIMARY_MODEL",
            env_path=None if use_default_env_path else str(env_path),
        )

    previous_model = existing_model if existing_model is not None else runtime_model
    expected_default = previous_model or "inherit"
    selected = selected_model or expected_default
    values = dotenv_values(env_path)
    assert values["EMBER_LITE_LLM_KEY"] == ("" if selected == "inherit" else selected)
    assert len(prompts) == 1
    assert prompts[0]["default"] == expected_default
    assert expected_default in prompts[0]["choices"]
    assert "inherit" in prompts[0]["choices"]
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize(
    ("runtime_key", "runtime_model"),
    [
        (None, None),
        ("EMBER_LITE_LLM_KEY", "CUSTOM_RUNTIME_MODEL"),
        ("WORKFLOW_COPILOT_LITE_LLM_KEY", "CUSTOM_RUNTIME_MODEL"),
    ],
)
def test_setup_wires_safety_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_key: str | None,
    runtime_model: str | None,
) -> None:
    monkeypatch.chdir(tmp_path)
    for model_key in ("EMBER_LITE_LLM_KEY", "WORKFLOW_COPILOT_LITE_LLM_KEY"):
        monkeypatch.delenv(model_key, raising=False)
    if runtime_key and runtime_model is not None:
        monkeypatch.setenv(runtime_key, runtime_model)
    env_path = tmp_path / "config" / "backend.env"
    monkeypatch.setattr(llm_setup.Confirm, "ask", lambda prompt, **_kwargs: "Gemini" in prompt)
    monkeypatch.setattr(llm_setup, "ask_secret", lambda *_args, **_kwargs: "test-gemini-key")
    monkeypatch.setattr(llm_setup, "capture_setup_event", MagicMock())
    monkeypatch.setattr(llm_setup, "console", MagicMock())
    safety_prompts: list[dict[str, object]] = []

    def ask_model(prompt: str, *, choices: list[str], default: str) -> str:
        if "Ember safety" in prompt:
            safety_prompts.append({"choices": choices, "default": default})
            return default
        return "1"

    monkeypatch.setattr(llm_setup.Prompt, "ask", ask_model)
    with patch.dict(os.environ):
        llm_setup.setup_llm_providers(env_path=env_path)

    values = dotenv_values(env_path)
    assert values["ENABLE_GEMINI"] == "true"
    assert values["GEMINI_API_KEY"] == "test-gemini-key"
    assert values["LLM_KEY"]
    assert values["EMBER_LITE_LLM_KEY"] == (runtime_model or "")
    assert len(safety_prompts) == 1
    assert safety_prompts[0]["default"] == (runtime_model or "inherit")
    assert values["LLM_KEY"] in safety_prompts[0]["choices"]
    assert not (tmp_path / ".env").exists()


def test_no_provider_skips_safety_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = tmp_path / "backend.env"
    monkeypatch.setattr(llm_setup.Confirm, "ask", lambda *_args, **_kwargs: False)
    prompt = MagicMock()
    monkeypatch.setattr(llm_setup.Prompt, "ask", prompt)
    monkeypatch.setattr(llm_setup, "capture_setup_event", MagicMock())
    monkeypatch.setattr(llm_setup, "console", MagicMock())

    with patch.dict(os.environ):
        llm_setup.setup_llm_providers(env_path=env_path)

    prompt.assert_not_called()
    assert "EMBER_LITE_LLM_KEY" not in dotenv_values(env_path)
