"""Shared LLM provider abstractions, retry logic, and structured JSON parsing.

Provides provider-agnostic interfaces for NVIDIA NIM (OpenAI-compatible) and
Google Gemini so Zero500's investigator and evaluator can swap models cleanly
without changing RAG or evaluation logic.
"""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

logger = logging.getLogger("zero500.llm")

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")

RETRYABLE_ERROR_TOKENS: tuple[str, ...] = (
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota",
    "resource_exhausted",
    "overloaded",
    "temporarily unavailable",
    "service unavailable",
    "502",
    "503",
    "504",
    "timeout",
    "timed out",
    "connection reset",
    "connection error",
    "apiconnectionerror",
    "internal server error",
)

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL | re.IGNORECASE)
_REPEATED_WORD_RE = re.compile(r"\b(\w{2,20})(?:\s+\1){7,}", re.IGNORECASE)
_REPEATED_UNICODE_ESCAPE_RE = re.compile(r"(\\u[0-9a-fA-F]{4})\1{7,}")
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


class LLMProviderError(RuntimeError):
    """Raised when an upstream LLM provider call fails."""


class LLMStructuredOutputError(LLMProviderError):
    """Raised when an LLM response cannot be validated against the target schema."""


@dataclass
class LLMResult(Generic[T]):
    """Typed structured completion result with token telemetry."""

    parsed: T
    provider: str
    model: str
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


def strip_reasoning_blocks(text: str) -> str:
    """Remove `<think>...</think>` reasoning blocks emitted by thinking models."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    if "<think>" in cleaned.lower():
        idx = cleaned.lower().find("<think>")
        cleaned = cleaned[:idx]
    return cleaned.strip()


def detect_repetition_loop(text: str) -> str | None:
    """Detect degenerate generation loops (repeated words/tokens/escapes) early."""
    if not text or len(text) < 64:
        return None
    tail = text[-800:]

    m_uni = _REPEATED_UNICODE_ESCAPE_RE.search(tail)
    if m_uni:
        return f"Repeated Unicode escape loop ({m_uni.group(1)})"

    m_word = _REPEATED_WORD_RE.search(tail)
    if m_word:
        return f"Repeated word loop ({m_word.group(1)!r})"

    trimmed_tail = tail[-400:].rstrip('"} \t\r\n')
    if len(trimmed_tail) >= 48:
        for unit_len in range(4, 25):
            unit = trimmed_tail[-unit_len:]
            if not unit.strip():
                continue
            if trimmed_tail.endswith(unit * 6):
                return f"Repeated token sequence ({unit!r})"
    return None


def _extract_balanced_json_objects(text: str) -> list[str]:
    """Extract balanced top-level `{...}` JSON substrings from arbitrary text."""
    objects: list[str] = []
    depth = 0
    start = -1
    in_string = False
    escape = False

    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                objects.append(text[start : idx + 1])
                start = -1
    return objects


def iter_json_candidates(raw_text: str) -> list[str]:
    """Return ordered JSON string candidates stripped of think tags and fences."""
    cleaned = strip_reasoning_blocks(raw_text)
    if not cleaned:
        return []

    candidates: list[str] = []

    def _add(item: str) -> None:
        s = item.strip()
        if s and s not in candidates:
            candidates.append(s)

    for match in _CODE_FENCE_RE.findall(cleaned):
        _add(match)

    _add(cleaned)

    for obj in _extract_balanced_json_objects(cleaned):
        _add(obj)

    return candidates


def _unwrap_schema_dict(parsed: Any, schema_name: str) -> list[Any]:
    """Handle models that accidentally wrap JSON in `properties` or `{SchemaName: ...}`."""
    variants: list[Any] = [parsed]
    if isinstance(parsed, dict):
        if isinstance(parsed.get("properties"), dict):
            variants.append(parsed["properties"])
        if isinstance(parsed.get(schema_name), dict):
            variants.append(parsed[schema_name])
        if len(parsed) == 1:
            only_val = next(iter(parsed.values()))
            if isinstance(only_val, dict):
                variants.append(only_val)
    return variants


_PRIORITY_ALIASES: dict[str, str] = {
    "immediate": "IMMEDIATE",
    "urgent": "IMMEDIATE",
    "critical": "IMMEDIATE",
    "high": "IMMEDIATE",
    "p0": "IMMEDIATE",
    "p1": "IMMEDIATE",
    "short_term": "SHORT_TERM",
    "short-term": "SHORT_TERM",
    "short term": "SHORT_TERM",
    "medium": "SHORT_TERM",
    "p2": "SHORT_TERM",
    "long_term": "LONG_TERM",
    "long-term": "LONG_TERM",
    "long term": "LONG_TERM",
    "low": "LONG_TERM",
    "p3": "LONG_TERM",
}


def _normalize_llm_payload(variant: Any, response_schema: type[T]) -> Any:
    """Safely normalize common open-weights LLM structural drift before Pydantic validation.

    Leaves the Pydantic models themselves strictly validated while recovering from
    harmless omissions/aliases (e.g., a RemediationStep omitting `description`
    when `action` already carries the full instruction, or lowercase priorities).
    """
    if not isinstance(variant, dict):
        return variant

    data = dict(variant)
    schema_name = response_schema.__name__

    if schema_name == "InvestigationReport":
        if data.get("matched_runbooks") is None:
            data["matched_runbooks"] = []

        conf = data.get("confidence_score")
        if isinstance(conf, (int, float)) and 1.0 < conf <= 100.0:
            data["confidence_score"] = round(conf / 100.0, 4)

        raw_evidence = data.get("evidence")
        if isinstance(raw_evidence, list):
            norm_evidence: list[Any] = []
            for item in raw_evidence:
                if isinstance(item, dict):
                    ev = dict(item)
                    if not ev.get("source"):
                        ev["source"] = str(
                            ev.get("timestamp")
                            or ev.get("metric")
                            or ev.get("log")
                            or ev.get("reference")
                            or "telemetry"
                        )
                    if not ev.get("detail"):
                        ev["detail"] = str(
                            ev.get("description")
                            or ev.get("details")
                            or ev.get("message")
                            or ev.get("value")
                            or ev.get("content")
                            or ev["source"]
                        )
                    norm_evidence.append(ev)
                elif isinstance(item, str) and item.strip():
                    norm_evidence.append({"source": "telemetry", "detail": item.strip()})
            data["evidence"] = norm_evidence

        raw_plan = data.get("remediation_plan")
        if isinstance(raw_plan, list):
            norm_plan: list[Any] = []
            for item in raw_plan:
                if isinstance(item, dict):
                    step = dict(item)
                    if not step.get("action"):
                        step["action"] = str(
                            step.get("title")
                            or step.get("step")
                            or step.get("summary")
                            or step.get("command")
                            or "Execute remediation step"
                        )
                    raw_prio = str(step.get("priority", "SHORT_TERM")).strip().lower()
                    step["priority"] = _PRIORITY_ALIASES.get(
                        raw_prio, str(step.get("priority", "SHORT_TERM")).strip().upper()
                    )
                    if not step.get("description"):
                        step["description"] = str(
                            step.get("details")
                            or step.get("detail")
                            or step.get("explanation")
                            or step.get("rationale")
                            or step.get("command")
                            or step["action"]
                        )
                    norm_plan.append(step)
            data["remediation_plan"] = norm_plan

    elif schema_name == "JudgeScore":
        score = data.get("alignment_score")
        if isinstance(score, (int, float)) and 1.0 < score <= 100.0:
            data["alignment_score"] = round(score / 100.0, 4)
        if not data.get("reasoning"):
            data["reasoning"] = str(
                data.get("explanation")
                or data.get("rationale")
                or "Evaluated against 3-part SRE rubric."
            )

    return data


def parse_structured_json(
    raw_text: str,
    response_schema: type[T],
    provider_name: str = "LLM",
) -> T:
    """Parse raw LLM output into ``response_schema``, handling think tags and loose JSON."""
    candidates = iter_json_candidates(raw_text)
    if not candidates:
        raise LLMStructuredOutputError(
            f"{provider_name} returned empty content for {response_schema.__name__}."
        )

    last_exc: Exception | None = None
    for candidate in candidates:
        parsed: Any = None
        for attempt_text in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
            try:
                parsed = json.loads(attempt_text, strict=False)
                break
            except Exception as exc:
                last_exc = exc

        if parsed is None:
            continue

        for raw_variant in _unwrap_schema_dict(parsed, response_schema.__name__):
            variant = _normalize_llm_payload(raw_variant, response_schema)
            try:
                return response_schema.model_validate(variant)
            except Exception as exc:
                last_exc = exc

    raise LLMStructuredOutputError(
        f"{provider_name} response could not be parsed into {response_schema.__name__}: {last_exc}\n"
        f"Raw response (first 400 chars): {raw_text[:400]}"
    ) from last_exc


def is_retryable_llm_exception(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (408, 429, 500, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(token in msg for token in RETRYABLE_ERROR_TOKENS)


def call_with_retry(
    fn: Callable[[], R],
    provider_name: str,
    *,
    max_retries: int = 4,
    max_backoff_seconds: float = 30.0,
) -> R:
    """Execute an upstream SDK call with exponential backoff on transient failures."""
    attempts = max(1, max_retries)
    for attempt in range(attempts):
        try:
            return fn()
        except LLMProviderError:
            raise
        except Exception as exc:
            if attempt < attempts - 1 and is_retryable_llm_exception(exc):
                delay = min(float(2 ** (attempt + 1)), max_backoff_seconds)
                logger.warning(
                    "%s transient error (attempt %d/%d), retrying in %.1fs: %s",
                    provider_name,
                    attempt + 1,
                    attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)
                continue
            raise LLMProviderError(f"{provider_name} API call failed: {exc}") from exc
    raise LLMProviderError(f"{provider_name} API call failed after {attempts} attempts")


class LLMProvider(ABC):
    provider_name: str = "unknown"
    model: str = ""

    @abstractmethod
    def generate_structured(
        self,
        prompt: str,
        response_schema: type[T],
        *,
        system_instruction: str | None = None,
        temperature: float = 0.1,
    ) -> LLMResult[T]:
        """Generate and validate a Pydantic-structured response with token telemetry."""
        ...
