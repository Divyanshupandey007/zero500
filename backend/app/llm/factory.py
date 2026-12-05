"""Factory for instantiating the configured LLM provider (NVIDIA NIM or Gemini)."""

from __future__ import annotations

from app.config import settings
from app.llm.base import LLMProvider

_PROVIDERS = ("nvidia", "gemini")


class LLMFactory:
    @staticmethod
    def create(
        provider: str | None = None,
        *,
        model: str | None = None,
    ) -> LLMProvider:
        resolved = (
            provider if provider is not None else settings.resolve_llm_provider()
        ).strip().lower()

        if resolved == "nvidia":
            from app.llm.nvidia_nim_provider import NvidiaNimProvider

            return NvidiaNimProvider(model=model)
        if resolved == "gemini":
            from app.llm.gemini_provider import GeminiProvider

            return GeminiProvider(model=model)

        raise ValueError(
            f"Unsupported LLM provider: {resolved!r}. Supported: {', '.join(_PROVIDERS)}"
        )
