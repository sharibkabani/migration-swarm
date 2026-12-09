"""LLM providers. Model ids are `<prefix>:<name>` (anthropic: / google_genai: / openai: / openrouter:), as in LangChain.

Each provider maps the role's `effort` onto its own reasoning control and reads its key from the env:
  claude   ANTHROPIC_API_KEY (or llm_backend: plan, the Claude Agent SDK on a Claude plan login)
  gemini   GOOGLE_API_KEY or GEMINI_API_KEY
  openai   OPENAI_API_KEY
  openrouter  OPENROUTER_API_KEY; names are OpenRouter slugs (`openrouter:anthropic/claude-haiku-5.5`), so one
              key mixes vendors. OpenAI-compatible API: effort goes out as reasoning_effort.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    prefix: str
    env_keys: tuple[str, ...]
    key_url: str
    note: str = ""

    def key(self) -> str | None:
        return next((os.environ[k] for k in self.env_keys if os.environ.get(k)), None)


PROVIDERS = {
    "claude": Provider("claude", "Claude (Anthropic)", "anthropic", ("ANTHROPIC_API_KEY",),
                       "https://platform.claude.com/settings/keys",
                       "Haiku 5.5 workers, Sonnet 5.5 for escalation. Can also run on your Claude plan login."),
    "gemini": Provider("gemini", "Gemini (Google)", "google_genai", ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
                       "https://aistudio.google.com/apikey",
                       "Gemini 3.8 Flash workers (free tier available), Gemini 4 Carbon for escalation."),
    "openai": Provider("openai", "OpenAI", "openai", ("OPENAI_API_KEY",),
                       "https://platform.openai.com/api-keys",
                       "GPT-6 Luna workers, GPT-6.2 Sol for escalation."),
    "openrouter": Provider("openrouter", "OpenRouter", "openrouter", ("OPENROUTER_API_KEY",),
                           "https://openrouter.ai/settings/keys",
                           "Claude Haiku 5.5 workers, GPT-6.2 Sol for escalation, with one key."),
}
OPENROUTER_URL = "https://openrouter.ai/api/v1"


def prefix_of(model: str) -> str:
    return model.split(":", 1)[0] if ":" in model else "anthropic"


def chat_model(model: str, effort: str, max_tokens: int, max_retries: int) -> BaseChatModel:
    prefix, name = prefix_of(model), model.split(":", 1)[-1]
    if prefix == "anthropic":
        from langchain_anthropic import ChatAnthropic

        class Chat(ChatAnthropic):
            # shortcut: langchain-anthropic <=1.9.0 calls .model_dump() on a message_delta's context_management, which
            # the API now sends as a plain dict (unmodeled in anthropic 2.x); drop this once upstream handles dicts
            def _make_message_chunk_from_anthropic_event(self, event, **kw):
                if isinstance(getattr(event, "context_management", None), dict):
                    event = event.model_copy(update={"context_management": None})
                return super()._make_message_chunk_from_anthropic_event(event, **kw)
        # adaptive thinking, as the API defaults to for these models; "summarized" returns the thinking text (for
        # the live views) where newer models omit it by default. Billing is the same either way.
        return Chat(model=name, max_tokens=max_tokens, max_retries=max_retries, streaming=True,
                    output_config={"effort": effort}, betas=["thinking-binding-controls-2026-08-01"],
                    # the caching middleware moves cache_control to the newest message each turn, which edits the
                    # replayed history; drop a thinking block that no longer matches instead of failing with a 400
                    thinking={"type": "adaptive", "display": "summarized",
                              "block_binding": {"prefix_mismatch_behavior": "drop_block"}})
    if prefix == "openai":
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=name, max_tokens=max_tokens, max_retries=max_retries, streaming=True,
                          stream_usage=True, reasoning_effort=effort)
    if prefix == "openrouter":
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=name, base_url=OPENROUTER_URL, api_key=PROVIDERS["openrouter"].key(),
                          max_tokens=max_tokens, max_retries=max_retries, streaming=True, stream_usage=True,
                          reasoning_effort=effort)
    if prefix == "google_genai":
        from langchain_google_genai import ChatGoogleGenerativeAI
        key = PROVIDERS["gemini"].key()
        return ChatGoogleGenerativeAI(model=name, max_output_tokens=max_tokens, max_retries=max_retries,
                                      streaming=True, thinking_level=effort, **({"google_api_key": key} if key else {}))
    raise ValueError(f"unknown model provider prefix {prefix!r} in {model!r}")


def supports_cache_control(model: str) -> bool:
    """Explicit cache breakpoints: Anthropic models, directly or through OpenRouter (which passes block-level
    `cache_control` on). OpenAI and Gemini cache prefixes on their own."""
    name = model.split(":", 1)[-1]
    return prefix_of(model) == "anthropic" or (prefix_of(model) == "openrouter" and name.startswith("anthropic/"))
