"""Unit tests for LLMFactory, NvidiaNimProvider, GeminiProvider, JSON recovery,
adaptive 400 parameter fallbacks, and NVIDIA NIM embeddings.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import config as config_module
from app.llm.base import (
    LLMProviderError,
    detect_repetition_loop,
    parse_structured_json,
    strip_reasoning_blocks,
)
from app.llm.factory import LLMFactory
from app.llm.nvidia_nim_provider import NvidiaNimProvider
from app.models.investigation import ActionPriority, InvestigationReport
from app.services.evaluator import JudgeScore
from app.services.vector_store import VectorStore

VALID_REPORT_JSON = """{
  "incident_id": "INC-5001",
  "executive_summary": "Checkout 500s caused by null session post-v2.4.1 deploy.",
  "suspected_root_cause": "NullPointerException in OrderController.process when session is null.",
  "confidence_score": 0.94,
  "matched_runbooks": [],
  "evidence": [
    {"source": "2026-10-12T14:22:05 ERROR", "detail": "NullPointerException at OrderController.java:84"}
  ],
  "remediation_plan": [
    {
      "action": "Run 'helm rollback checkout-service-prod'",
      "priority": "IMMEDIATE",
      "description": "Rollback deployment v2.4.1 immediately.",
      "runbook_reference": "Runbook: Checkout Service NullPointer & Auth Failure Triage"
    }
  ],
  "requires_human_escalation": true
}"""


def _mock_completion(content: str, prompt_tokens: int = 120, completion_tokens: int = 80):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=content, reasoning_content=None),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def test_parse_structured_json_strips_think_tags_and_markdown_fences() -> None:
    wrapped = f"<think>Let me analyze the logs carefully...</think>\n```json\n{VALID_REPORT_JSON}\n```"
    parsed = parse_structured_json(wrapped, InvestigationReport, provider_name="NVIDIA NIM")
    assert parsed.incident_id == "INC-5001"
    assert parsed.remediation_plan[0].priority == ActionPriority.IMMEDIATE
    assert strip_reasoning_blocks("<think>secret</think>hello") == "hello"


def test_detect_repetition_loop_flags_degenerate_word_runs() -> None:
    bad_text = "normal start " + ("error " * 12) + ("timeout " * 12)
    assert detect_repetition_loop(bad_text) is not None
    assert detect_repetition_loop(VALID_REPORT_JSON) is None


def test_nvidia_nim_provider_parses_structured_report_and_usage(mocker) -> None:
    provider = NvidiaNimProvider(
        api_key="nvapi-test",
        model="mistralai/mistral-large-2-instruct",
        stream=False,
        max_retries=1,
    )
    provider._client = MagicMock()
    provider._client.chat.completions.create.return_value = _mock_completion(
        f"```json\n{VALID_REPORT_JSON}\n```", prompt_tokens=310, completion_tokens=140
    )

    res = provider.generate_structured(
        prompt="Investigate INC-5001",
        response_schema=InvestigationReport,
        system_instruction="You are Zero500.",
    )
    assert res.provider == "nvidia"
    assert res.model == "mistralai/mistral-large-2-instruct"
    assert res.parsed.incident_id == "INC-5001"
    assert res.prompt_tokens == 310
    assert res.output_tokens == 140
    assert res.total_tokens == 450


def test_nvidia_nim_provider_handles_streaming_chunks_and_adaptive_400_fallback() -> None:
    provider = NvidiaNimProvider(
        api_key="nvapi-test",
        model="meta/llama-3.3-70b-instruct",
        stream=True,
        max_retries=1,
    )
    calls = []

    def _fake_create(**kwargs):
        calls.append(kwargs)
        if "extra_body" in kwargs:
            err = RuntimeError("400 Bad Request: chat_template_kwargs not supported")
            err.status_code = 400
            raise err
        # Stream valid JudgeScore JSON across 2 chunks + trailing usage chunk
        return iter(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason=None,
                            delta=SimpleNamespace(
                                content='{"identifies_failing_component": true, "identifies_trigger": true, ',
                                reasoning_content=None,
                            ),
                        )
                    ],
                    usage=None,
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            finish_reason="stop",
                            delta=SimpleNamespace(
                                content='"explains_causal_chain": true, "alignment_score": 0.95, "reasoning": "Exact match."}',
                                reasoning_content=None,
                            ),
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=90, completion_tokens=30, total_tokens=120
                    ),
                ),
            ]
        )

    provider._client = MagicMock()
    provider._client.chat.completions.create.side_effect = _fake_create

    res = provider.generate_structured(
        prompt="Grade this RCA", response_schema=JudgeScore, temperature=0.0
    )
    assert res.parsed.alignment_score == 0.95
    assert res.total_tokens == 120
    assert len(calls) == 2
    assert "extra_body" in calls[0]
    assert "extra_body" not in calls[1]
    assert provider._supports_chat_template_kwargs is False


def test_nvidia_nim_provider_corrective_retry_recovers_from_invalid_first_json() -> None:
    provider = NvidiaNimProvider(
        api_key="nvapi-test",
        model="mistralai/mistral-large-2-instruct",
        stream=False,
        max_retries=1,
    )
    provider._client = MagicMock()
    provider._client.chat.completions.create.side_effect = [
        _mock_completion("Sorry, here is some malformed non-json text"),
        _mock_completion(VALID_REPORT_JSON),
    ]

    res = provider.generate_structured(
        prompt="Investigate INC-5001", response_schema=InvestigationReport
    )
    assert res.parsed.incident_id == "INC-5001"
    assert provider._client.chat.completions.create.call_count == 2


def test_llm_factory_selects_nvidia_or_gemini_and_rejects_unknown(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("LLM_PROVIDER", "nvidia")
    prov = LLMFactory.create()
    assert isinstance(prov, NvidiaNimProvider)

    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        LLMFactory.create(provider="unknown_provider")


def test_nvidia_nim_embeddings_passes_input_type_and_validates_dimensions(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_PROVIDER", "nvidia")
    monkeypatch.setattr(config_module.settings, "EMBEDDING_DIMENSIONS", 4)
    store = VectorStore.__new__(VectorStore)
    store._gemini_client = None
    store._nvidia_client = MagicMock()
    store._nvidia_client.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.1, 0.2, 0.3, 0.4])]
    )

    vec = store.get_embedding("HikariCP timeout", input_type="query")
    assert vec == [0.1, 0.2, 0.3, 0.4]
    kwargs = store._nvidia_client.embeddings.create.call_args.kwargs
    assert kwargs["extra_body"] == {"input_type": "query", "truncate": "END"}

    # Mismatched dimensions should fail with actionable error message
    monkeypatch.setattr(config_module.settings, "EMBEDDING_DIMENSIONS", 768)
    with pytest.raises(ValueError, match="Embedding dimension mismatch"):
        store.get_embedding("HikariCP timeout", input_type="query")


def test_nvidia_nim_provider_wraps_non_retryable_errors() -> None:
    provider = NvidiaNimProvider(
        api_key="nvapi-test", stream=False, max_retries=1
    )
    provider._client = MagicMock()
    provider._client.chat.completions.create.side_effect = RuntimeError("401 Unauthorized")

    with pytest.raises(LLMProviderError, match="NVIDIA NIM API call failed"):
        provider.generate_structured("hi", JudgeScore)


def test_parse_structured_json_recovers_missing_remediation_description_and_priority_case() -> None:
    """Reproduces the live NVIDIA NIM INC-5003 failure where description was omitted on step 2."""
    raw = """{
      "incident_id": "INC-5003",
      "executive_summary": "Stripe gateway latency triggered socket timeouts.",
      "suspected_root_cause": "Upstream api.stripe.com latency exceeded 5000ms timeout.",
      "confidence_score": 92,
      "matched_runbooks": null,
      "evidence": [
        {"timestamp": "2026-10-12T08:44:11Z", "message": "SocketTimeoutException after 5000ms"}
      ],
      "remediation_plan": [
        {
          "action": "Open Stripe circuit breaker",
          "priority": "immediate",
          "description": "Prevent cascading worker thread exhaustion.",
          "runbook_reference": null
        },
        {
          "action": "Add Stripe API fallback response and monitor status.stripe.com",
          "priority": "long-term",
          "runbook_reference": null
        }
      ],
      "requires_human_escalation": false
    }"""
    parsed = parse_structured_json(raw, InvestigationReport, provider_name="NVIDIA NIM")
    assert parsed.incident_id == "INC-5003"
    assert parsed.confidence_score == 0.92
    assert parsed.matched_runbooks == []
    assert parsed.evidence[0].source == "2026-10-12T08:44:11Z"
    assert parsed.evidence[0].detail == "SocketTimeoutException after 5000ms"
    assert parsed.remediation_plan[0].priority == ActionPriority.IMMEDIATE
    assert parsed.remediation_plan[1].priority == ActionPriority.LONG_TERM
    assert parsed.remediation_plan[1].description.startswith("Add Stripe API fallback")


def test_nvidia_schema_guide_expands_nested_remediation_fields_inline() -> None:
    from app.llm.nvidia_nim_provider import _build_schema_guide

    guide = _build_schema_guide(InvestigationReport)
    assert '"remediation_plan"' in guide
    assert '"description"' in guide
    assert '"IMMEDIATE | SHORT_TERM | LONG_TERM"' in guide
    assert "$defs" not in guide.split("CRITICAL RULES:")[0]
