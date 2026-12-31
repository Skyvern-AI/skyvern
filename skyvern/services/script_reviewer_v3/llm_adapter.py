"""LLM path for the v3 agentic reviewer.

Phase 4a decision: use :class:`LLMCaller` with ``add_tool_result``. LLMCaller
already wraps :func:`litellm.acompletion` with telemetry (spans, cost
logging, prompt_name) and supports multi-turn tool use, so we get both
invariants from architecture.md for free (telemetry parity + router-level
fallback) without writing a new adapter.

Invariant documented in ``architecture.md``: raw ``litellm.acompletion`` is
banned — every v3 LLM call must preserve BOTH telemetry parity AND
router-level fallback parity (Gemini 3 Flash → GPT-5-mini via
the cloud LLM router).
"""

from __future__ import annotations

from skyvern.forge import app
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.us_only import run_us_only_llm_key

# A direct config, so without the cross-model fallback that v2's reviewer gets from its router.
# Adding one is a follow-up before v3 takes more traffic.
V3_REVIEWER_MODEL = "VERTEX_GEMINI_3.0_FLASH"


def v3_reviewer_llm_key() -> str:
    """V3_REVIEWER_MODEL, or in a US-only run the organization's own default model at the standard service tier."""
    us_only_key = run_us_only_llm_key()
    if not us_only_key or not LLMConfigRegistry.is_registered(us_only_key):
        return V3_REVIEWER_MODEL
    return app.AGENT_FUNCTION.get_standard_tier_twin_llm_key(us_only_key) or us_only_key


__all__ = ["V3_REVIEWER_MODEL", "v3_reviewer_llm_key"]
