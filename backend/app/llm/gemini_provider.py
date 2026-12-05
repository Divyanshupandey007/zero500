"""Google Gemini LLM provider with structured Pydantic output and retry backoff."""

from __future__ import annotations

import os
from typing import TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.config import settings
from app.llm.base import (
    LLMProvider,
    LLMResult,
    call_with_retry,
    parse_structured_json,
)

T = TypeVar("T", bound=BaseModel)


class GeminiProvider(LLMProvider):
    provider_name: str = "gemini"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        max_retries: int = 4,
    ) -> None:
        resolved_key = (
            api_key
            if api_key is not None
            else (settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY", ""))
        ).strip()
        if not resolved_key:
            raise ValueError(
                "No Gemini API key configured. Set GEMINI_API_KEY in backend/.env"
            )
        self.model = (
            settings.resolve_llm_model("gemini") if model is None else model
        )
        self._max_retries = max(1, max_retries)
        self._client = genai.Client(api_key=resolved_key)

    def generate_structured(
        self,
        prompt: str,
        response_schema: type[T],
        *,
        system_instruction: str | None = None,
        temperature: float = 0.1,
    ) -> LLMResult[T]:
        response = call_with_retry(
            lambda: self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=response_schema,
                    temperature=temperature,
                ),
            ),
            provider_name="Gemini",
            max_retries=self._max_retries,
        )

        if isinstance(response.parsed, response_schema):
            parsed = response.parsed
        else:
            parsed = parse_structured_json(
                response.text or "", response_schema, provider_name="Gemini"
            )

        usage = getattr(response, "usage_metadata", None)
        prompt_t = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_t = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_t = int(
            getattr(usage, "total_token_count", prompt_t + output_t)
            or (prompt_t + output_t)
        )
        return LLMResult(
            parsed=parsed,
            provider=self.provider_name,
            model=self.model,
            prompt_tokens=prompt_t,
            output_tokens=output_t,
            total_tokens=total_t,
        )
