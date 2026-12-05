"""NVIDIA NIM OpenAI-compatible LLM provider for Zero500.

Adapted from CodeRevive's production-tested NvidiaNimProvider:
- Uses the official ``openai`` SDK pointed at ``https://integrate.api.nvidia.com/v1``.
- Supports streaming with live repetition-loop detection and token accounting.
- Thread-safe adaptive 400 parameter fallback (``chat_template_kwargs``,
  ``stream_options``, ``max_tokens``, ``response_format``, ``frequency_penalty``, ``top_p``).
- Enforces Pydantic v2 structured JSON output with schema guidance and 1 corrective retry.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, TypeVar

from pydantic import BaseModel

from app.config import settings
from app.llm.base import (
    LLMProvider,
    LLMProviderError,
    LLMResult,
    LLMStructuredOutputError,
    call_with_retry,
    detect_repetition_loop,
    parse_structured_json,
)

T = TypeVar("T", bound=BaseModel)

_MAX_TOKEN_STEP_DOWNS: tuple[int | None, ...] = (8192, 4096, 2048, None)


def _is_client_400_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (400, 422):
        return True
    msg = str(exc).lower()
    return (
        "400" in msg
        or "422" in msg
        or "bad request" in msg
        or "unprocessable" in msg
        or "invalid_request_error" in msg
    )


def _error_mentions_any(exc: Exception, tokens: tuple[str, ...]) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in tokens)


def _render_schema_skeleton(schema: dict[str, Any], defs: dict[str, Any]) -> Any:
    """Recursively expand JSON Schema + ``$defs`` into a concrete inline JSON template."""
    if "$ref" in schema:
        ref_name = str(schema["$ref"]).split("/")[-1]
        return _render_schema_skeleton(defs.get(ref_name, {}), defs)

    if "anyOf" in schema:
        non_null = [opt for opt in schema["anyOf"] if opt.get("type") != "null"]
        nullable = any(opt.get("type") == "null" for opt in schema["anyOf"])
        rendered = (
            _render_schema_skeleton(non_null[0], defs) if non_null else None
        )
        return f"{rendered} | null" if nullable and isinstance(rendered, str) else rendered

    if "enum" in schema:
        return " | ".join(str(v) for v in schema["enum"])

    schema_type = schema.get("type")
    if schema_type == "object":
        props = schema.get("properties", {})
        return {k: _render_schema_skeleton(v, defs) for k, v in props.items()}
    if schema_type == "array":
        item_schema = schema.get("items", {})
        return [_render_schema_skeleton(item_schema, defs)]
    if schema_type == "boolean":
        return True
    if schema_type in ("number", "integer"):
        return 0.0 if schema_type == "number" else 0
    desc = schema.get("description")
    return f"<string: {desc}>" if desc else "<string>"


def _build_schema_guide(response_schema: type[BaseModel]) -> str:
    """Render an inline concrete JSON skeleton so open-weights models populate every required nested key."""
    raw_schema = response_schema.model_json_schema()
    skeleton = _render_schema_skeleton(raw_schema, raw_schema.get("$defs", {}))
    skeleton_json = json.dumps(skeleton, indent=2)
    return (
        "OUTPUT FORMAT (STRICT):\n"
        "Respond ONLY with a single valid JSON object (no markdown fences, no commentary, no `<think>` tags) "
        f"matching this EXACT structure for `{response_schema.__name__}`:\n"
        f"{skeleton_json}\n"
        "CRITICAL RULES:\n"
        "- Populate EVERY required field on every object and nested list item (for example, every item in "
        "`remediation_plan` MUST include `action`, `priority`, `description`, and `runbook_reference`; "
        "every item in `evidence` MUST include both `source` and `detail`).\n"
        "- Enum fields (like `priority`) MUST use one of the exact uppercase values shown.\n"
        "- Do NOT wrap your answer inside a `properties`, `$defs`, or JSON Schema envelope."
    )


def _extract_message_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif hasattr(item, "text") and isinstance(item.text, str):
                parts.append(item.text)
        return "".join(parts)
    return ""


def _extract_usage(obj: Any) -> tuple[int, int, int]:
    usage = getattr(obj, "usage", None)
    if usage is None:
        return 0, 0, 0
    prompt_t = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_t = int(getattr(usage, "completion_tokens", 0) or 0)
    total_t = int(getattr(usage, "total_tokens", prompt_t + output_t) or (prompt_t + output_t))
    return prompt_t, output_t, total_t


class NvidiaNimProvider(LLMProvider):
    """NVIDIA NIM OpenAI-compatible provider with streaming, fallbacks, and JSON enforcement."""

    provider_name: str = "nvidia"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        max_retries: int = 4,
        max_tokens: int | None = None,
        timeout_seconds: float | None = None,
        stream: bool | None = None,
        enable_thinking: bool | None = None,
    ) -> None:
        resolved_key = (
            api_key
            if api_key is not None
            else (settings.NVIDIA_API_KEY or os.environ.get("NVIDIA_API_KEY", ""))
        ).strip()
        if not resolved_key:
            raise ValueError(
                "No NVIDIA NIM API key configured. Set NVIDIA_API_KEY in backend/.env"
            )

        self.base_url = (
            settings.NVIDIA_BASE_URL if base_url is None else base_url
        ).rstrip("/")
        self.model = (
            settings.resolve_llm_model("nvidia") if model is None else model
        )
        self._max_retries = max(1, max_retries)
        self.max_tokens = (
            settings.NVIDIA_MAX_TOKENS if max_tokens is None else max_tokens
        )
        self.timeout_seconds = (
            settings.NVIDIA_TIMEOUT_SECONDS
            if timeout_seconds is None
            else timeout_seconds
        )
        self.stream = settings.NVIDIA_STREAM if stream is None else stream
        self.enable_thinking = (
            settings.NVIDIA_ENABLE_THINKING
            if enable_thinking is None
            else enable_thinking
        )

        # Learned per-endpoint capabilities (thread-safe across evaluation workers)
        self._cap_lock = threading.Lock()
        self._supports_chat_template_kwargs: bool = True
        self._supports_response_format: bool = True
        self._supports_stream_options: bool = True
        self._effective_max_tokens: int | None = (
            self.max_tokens if self.max_tokens and self.max_tokens > 0 else None
        )

        try:
            from openai import OpenAI
        except ImportError as exc:
            raise ImportError(
                "openai package is not installed. Run: pip install openai"
            ) from exc

        try:
            self._client = OpenAI(
                base_url=self.base_url,
                api_key=resolved_key,
                timeout=self.timeout_seconds,
            )
        except TypeError:
            self._client = OpenAI(base_url=self.base_url, api_key=resolved_key)

    def _build_messages(
        self, prompt: str, system_instruction: str | None = None
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})
        return messages

    def _collect_completion(
        self, completion: Any
    ) -> tuple[str, str | None, str | None, int, tuple[int, int, int]]:
        """Collect ``(content, finish_reason, loop_reason, reasoning_chars, usage)``."""
        # Non-streaming response object (also used by unit-test mocks)
        if hasattr(completion, "choices"):
            choices = getattr(completion, "choices", None) or []
            if not choices:
                raise LLMProviderError("NVIDIA NIM returned no completion choices.")
            choice = choices[0]
            finish_reason = getattr(choice, "finish_reason", None)
            message = getattr(choice, "message", None)
            content = _extract_message_text(message) if message is not None else ""
            reasoning = (
                getattr(message, "reasoning_content", None)
                if message is not None
                else None
            )
            reasoning_chars = len(str(reasoning)) if reasoning else 0
            loop_reason = detect_repetition_loop(content) if content else None
            usage = _extract_usage(completion)
            return content, finish_reason, loop_reason, reasoning_chars, usage

        # Streaming chunk iterator
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason: str | None = None
        reasoning_chars = 0
        next_reasoning_check_at = 512
        total_chars = 0
        next_loop_check_at = 256
        loop_reason: str | None = None
        usage: tuple[int, int, int] = (0, 0, 0)

        try:
            for chunk in completion:
                chunk_usage = _extract_usage(chunk)
                if chunk_usage[2] > 0:
                    usage = chunk_usage
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    r_str = str(reasoning)
                    reasoning_parts.append(r_str)
                    reasoning_chars += len(r_str)
                    if reasoning_chars >= next_reasoning_check_at:
                        r_tail = "".join(reasoning_parts)[-1000:]
                        r_loop = detect_repetition_loop(r_tail)
                        if r_loop:
                            loop_reason = f"Reasoning stream loop: {r_loop}"
                            break
                        next_reasoning_check_at = reasoning_chars + 512
                piece = getattr(delta, "content", None)
                if piece is not None:
                    p_str = str(piece)
                    content_parts.append(p_str)
                    total_chars += len(p_str)
                    if total_chars >= next_loop_check_at:
                        tail = "".join(content_parts)[-1000:]
                        loop_reason = detect_repetition_loop(tail)
                        if loop_reason:
                            break
                        next_loop_check_at = total_chars + 160
        finally:
            if loop_reason and hasattr(completion, "close"):
                try:
                    completion.close()
                except Exception:
                    pass

        return "".join(content_parts), finish_reason, loop_reason, reasoning_chars, usage

    def _next_lower_max_tokens(self, current: int | None) -> int | None:
        if current is None:
            return None
        for step in _MAX_TOKEN_STEP_DOWNS:
            if step is None or step < current:
                return step
        return None

    def _invoke_completion(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        enable_thinking: bool,
        response_format: dict[str, Any] | None = None,
        frequency_penalty: float | None = None,
    ) -> tuple[str, str | None, str | None, int, tuple[int, int, int]]:
        """Execute one NVIDIA NIM chat completion call with adaptive 400 fallbacks."""
        with self._cap_lock:
            use_thinking = self._supports_chat_template_kwargs
            active_max_tokens = self._effective_max_tokens
            active_response_format = (
                response_format if self._supports_response_format else None
            )
            use_stream_options = self.stream and self._supports_stream_options

        active_freq_penalty = frequency_penalty
        use_top_p = True

        def _call() -> tuple[str, str | None, str | None, int, tuple[int, int, int]]:
            nonlocal use_thinking, active_max_tokens, active_response_format
            nonlocal active_freq_penalty, use_top_p, use_stream_options

            for _ in range(8):
                request_kwargs: dict[str, Any] = {
                    "model": self.model,
                    "messages": messages,
                    "temperature": temperature,
                }
                if use_top_p:
                    request_kwargs["top_p"] = 0.95
                if self.stream:
                    request_kwargs["stream"] = True
                    if use_stream_options:
                        request_kwargs["stream_options"] = {"include_usage": True}
                if active_max_tokens is not None and active_max_tokens > 0:
                    request_kwargs["max_tokens"] = active_max_tokens
                if use_thinking:
                    request_kwargs["extra_body"] = {
                        "chat_template_kwargs": {"enable_thinking": enable_thinking}
                    }
                if active_response_format is not None:
                    request_kwargs["response_format"] = active_response_format
                if active_freq_penalty is not None:
                    request_kwargs["frequency_penalty"] = active_freq_penalty

                try:
                    completion = self._client.chat.completions.create(**request_kwargs)
                except Exception as exc:
                    if not _is_client_400_error(exc):
                        raise
                    if use_stream_options and _error_mentions_any(
                        exc, ("stream_options", "include_usage")
                    ):
                        use_stream_options = False
                        with self._cap_lock:
                            self._supports_stream_options = False
                        continue
                    if use_thinking and _error_mentions_any(
                        exc, ("chat_template_kwargs", "enable_thinking", "extra_body")
                    ):
                        use_thinking = False
                        with self._cap_lock:
                            self._supports_chat_template_kwargs = False
                        continue
                    if active_max_tokens is not None and _error_mentions_any(
                        exc, ("max_tokens", "max_completion_tokens", "maximum", "context length")
                    ):
                        next_cap = self._next_lower_max_tokens(active_max_tokens)
                        active_max_tokens = next_cap
                        with self._cap_lock:
                            self._effective_max_tokens = next_cap
                        continue
                    if active_response_format is not None and _error_mentions_any(
                        exc, ("response_format", "json_object", "structured")
                    ):
                        active_response_format = None
                        with self._cap_lock:
                            self._supports_response_format = False
                        continue
                    if active_freq_penalty is not None and _error_mentions_any(
                        exc, ("frequency_penalty",)
                    ):
                        active_freq_penalty = None
                        continue
                    if use_top_p and _error_mentions_any(exc, ("top_p",)):
                        use_top_p = False
                        continue
                    # Generic 400 fallback: shed optional extras one by one
                    if use_stream_options:
                        use_stream_options = False
                        with self._cap_lock:
                            self._supports_stream_options = False
                        continue
                    if use_thinking:
                        use_thinking = False
                        with self._cap_lock:
                            self._supports_chat_template_kwargs = False
                        continue
                    if active_response_format is not None:
                        active_response_format = None
                        with self._cap_lock:
                            self._supports_response_format = False
                        continue
                    if use_top_p:
                        use_top_p = False
                        continue
                    raise
                return self._collect_completion(completion)

            raise LLMProviderError(
                f"NVIDIA NIM request failed after parameter fallbacks for model {self.model}."
            )

        return call_with_retry(_call, "NVIDIA NIM", max_retries=self._max_retries)

    def generate_structured(
        self,
        prompt: str,
        response_schema: type[T],
        *,
        system_instruction: str | None = None,
        temperature: float = 0.1,
    ) -> LLMResult[T]:
        schema_guide = _build_schema_guide(response_schema)
        combined_system = (
            f"{system_instruction}\n\n{schema_guide}"
            if system_instruction
            else schema_guide
        )
        base_messages = self._build_messages(prompt, combined_system)
        first_format: dict[str, Any] | None = (
            None if self.enable_thinking else {"type": "json_object"}
        )

        raw_text, finish_reason, loop_reason, reasoning_chars, usage = (
            self._invoke_completion(
                base_messages,
                temperature=temperature,
                enable_thinking=self.enable_thinking,
                response_format=first_format,
            )
        )

        first_error: Exception | None = None
        if loop_reason:
            first_error = LLMStructuredOutputError(
                f"NVIDIA NIM entered repetition loop: {loop_reason}"
            )
        elif not raw_text.strip():
            hint = (
                f" ({reasoning_chars} reasoning chars consumed max_tokens)"
                if reasoning_chars
                else ""
            )
            first_error = LLMStructuredOutputError(
                f"NVIDIA NIM returned empty content for {response_schema.__name__}{hint}."
            )
        else:
            try:
                parsed = parse_structured_json(
                    raw_text, response_schema, provider_name="NVIDIA NIM"
                )
                return self._build_result(parsed, combined_system, prompt, raw_text, usage)
            except LLMStructuredOutputError as exc:
                first_error = exc

        # 1 clean corrective retry (always with thinking disabled so 100% of budget goes to JSON)
        retry_prompt = (
            f"{prompt}\n\n"
            f"CORRECTION: Your previous response could not be validated ({first_error}). "
            f"Return ONLY one complete, valid JSON object matching the `{response_schema.__name__}` schema. "
            "No markdown fences, no commentary, no schema wrapper."
        )
        retry_messages = self._build_messages(retry_prompt, combined_system)
        raw_text_2, finish_reason_2, loop_reason_2, _, usage_2 = self._invoke_completion(
            retry_messages,
            temperature=max(temperature, 0.2) if loop_reason else temperature,
            enable_thinking=False,
            response_format={"type": "json_object"},
            frequency_penalty=0.25 if loop_reason else None,
        )
        if loop_reason_2:
            raise LLMStructuredOutputError(
                f"NVIDIA NIM produced degenerate output on retry for {response_schema.__name__}: {loop_reason_2}"
            )
        if not raw_text_2.strip():
            raise LLMStructuredOutputError(
                f"NVIDIA NIM returned empty content on retry for {response_schema.__name__} "
                f"(finish_reason={finish_reason_2})."
            )
        parsed_2 = parse_structured_json(
            raw_text_2, response_schema, provider_name="NVIDIA NIM"
        )
        total_usage = (
            usage[0] + usage_2[0],
            usage[1] + usage_2[1],
            usage[2] + usage_2[2],
        )
        return self._build_result(parsed_2, combined_system, retry_prompt, raw_text_2, total_usage)

    def _build_result(
        self,
        parsed: T,
        system_text: str,
        user_text: str,
        raw_output: str,
        usage: tuple[int, int, int],
    ) -> LLMResult[T]:
        prompt_t, output_t, total_t = usage
        # Fallback conservative token estimate when streaming backend omits usage
        if total_t == 0:
            prompt_t = max(1, (len(system_text) + len(user_text)) // 4)
            output_t = max(1, len(raw_output) // 4)
            total_t = prompt_t + output_t
        return LLMResult(
            parsed=parsed,
            provider=self.provider_name,
            model=self.model,
            prompt_tokens=prompt_t,
            output_tokens=output_t,
            total_tokens=total_t,
        )
