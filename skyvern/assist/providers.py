"""The model providers `skyvern assist` can use with the person's own key, besides Anthropic."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChatProvider:
    label: str
    key_env: str
    # Empty when the person has to give it (SKYVERN_ASSIST_BASE_URL).
    base_url: str = ""
    key_required: bool = True
    # OpenAI refuses function tools with reasoning on /chat/completions for GPT-5.4 and later, so these use /responses.
    responses_api: bool = False
    custom_base_url: bool = False
    # Counts hidden reasoning too, so providers with reasoning models need more room.
    max_tokens: int = 4096
    # Kimi's thinking models refuse a tool result unless their reasoning_content comes back with the call.
    replay_reasoning: bool = False


REASONING_MAX_TOKENS = 16384


CHAT_PROVIDERS: dict[str, ChatProvider] = {
    "openai": ChatProvider(
        "OpenAI", "OPENAI_API_KEY", "https://api.openai.com/v1", responses_api=True, max_tokens=REASONING_MAX_TOKENS
    ),
    "gemini": ChatProvider(
        "Gemini",
        "GEMINI_API_KEY",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        max_tokens=REASONING_MAX_TOKENS,
    ),
    "xai": ChatProvider("xAI", "XAI_API_KEY", "https://api.x.ai/v1", max_tokens=REASONING_MAX_TOKENS),
    "openrouter": ChatProvider("OpenRouter", "OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
    "groq": ChatProvider("Groq", "GROQ_API_KEY", "https://api.groq.com/openai/v1"),
    "moonshot": ChatProvider(
        "Moonshot",
        "MOONSHOT_API_KEY",
        "https://api.moonshot.ai/v1",
        max_tokens=REASONING_MAX_TOKENS,
        replay_reasoning=True,
    ),
    "novita": ChatProvider("Novita", "NOVITA_API_KEY", "https://api.novita.ai/openai/v1"),
    "volcengine": ChatProvider("Volcengine", "VOLCENGINE_API_KEY", "https://ark.cn-beijing.volces.com/api/v3"),
    "azure": ChatProvider(
        "Azure OpenAI", "AZURE_API_KEY", responses_api=True, custom_base_url=True, max_tokens=REASONING_MAX_TOKENS
    ),
    "ollama": ChatProvider(
        "Ollama", "OLLAMA_API_KEY", "http://localhost:11434/v1", key_required=False, custom_base_url=True
    ),
    "openai_compatible": ChatProvider(
        "OpenAI compatible", "OPENAI_COMPATIBLE_API_KEY", key_required=False, custom_base_url=True
    ),
}
PROVIDER_NAMES = ("skyvern", "anthropic", *CHAT_PROVIDERS)
