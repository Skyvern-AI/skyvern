"""Regression test for #9865: built-in OpenAI LLM configs must not pin
model ids OpenAI has published shutdown dates for.

Dates and named replacements: https://platform.openai.com/docs/deprecations
(re-checked 2026-12-09). The test parses the registry source instead of
importing it so it needs no app dependencies. If this fails, an
ENABLE_OPENAI config points at a model OpenAI has already shut down or
announced for shutdown - repin it to the named replacement.
"""

import ast
from pathlib import Path

REGISTRY = Path(__file__).parents[2] / "skyvern" / "forge" / "sdk" / "api" / "llm" / "config_registry.py"

# OpenAI model ids with a published shutdown date, and OpenAI's named
# replacement for each (deprecations table, re-checked 2026-12-09).
SHUTDOWN_MODEL_IDS: dict[str, str] = {
    "gpt-4.5-preview": "gpt-4.1",  # shut down 2025-07-14
    "gpt-4-turbo": "gpt-5.6-sol",  # shut down 2026-10-23
    "gpt-4.1-nano": "gpt-5.6-luna",  # shut down 2026-10-23
    "o3-mini": "gpt-5.6-sol",  # shut down 2026-10-23
    "o4-mini": "gpt-5.6-terra",  # shut down 2026-10-23
    "gpt-5": "gpt-6.2-sol",  # shuts down 2026-12-11
    "gpt-5-2025-08-07": "gpt-6.2-sol",  # shuts down 2026-12-11
    "gpt-5-mini": "gpt-6.1-terra",  # shuts down 2026-12-11
    "gpt-5-mini-2025-08-07": "gpt-6.1-terra",  # shuts down 2026-12-11
    "gpt-5-nano": "gpt-6-luna",  # shuts down 2026-12-11
    "gpt-5-nano-2025-08-07": "gpt-6-luna",  # shuts down 2026-12-11
}


def _openai_section_model_ids() -> list[str]:
    """Model ids pinned by LLMConfig/LLMRouterModelConfig calls inside the
    `if settings.ENABLE_OPENAI:` block of the registry."""
    tree = ast.parse(REGISTRY.read_text())
    pinned: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.If) and isinstance(node.test, ast.Attribute) and node.test.attr == "ENABLE_OPENAI"):
            continue
        for call in ast.walk(node):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in {"LLMConfig", "LLMRouterModelConfig"}):
                continue
            if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                pinned.append(call.args[0].value)
    return pinned


def test_openai_configs_do_not_pin_shutdown_model_ids() -> None:
    offenders = sorted(model for model in _openai_section_model_ids() if model in SHUTDOWN_MODEL_IDS)
    assert not offenders, (
        "built-in OpenAI LLM configs pin model ids OpenAI has shut down or "
        f"announced for shutdown; repin them to the named replacements: {offenders!r}"
    )


def test_openai_section_registers_configs() -> None:
    # Guard against the extraction above silently matching nothing.
    assert len(_openai_section_model_ids()) >= 10
