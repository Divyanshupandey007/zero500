"""Unit tests for EvaluationEngine: cache bypass, rubric judge calibration,
multi-slice aggregation, and retrieval-only benchmarking.
"""

from unittest.mock import MagicMock

from app.llm.base import LLMResult
from app.models.investigation import (
    ActionPriority,
    EvidenceItem,
    InvestigationReport,
    MatchedRunbook,
    RemediationStep,
)
from app.services.evaluator import JudgeScore, evaluation_engine
from app.services.investigator import InvestigationTrace, investigator_service


def _fake_trace(incident, retrieval_mode: str = "hybrid") -> InvestigationTrace:
    is_out_of_kb = incident.id == "INC-EVAL-18"
    retrieved_docs = (
        []
        if is_out_of_kb
        else [
            {
                "id": 1,
                "title": (
                    "Runbook: Checkout Service NullPointer & Auth Failure Triage"
                    if "checkout" in incident.service
                    else "Runbook: HikariCP Connection Pool Exhaustion on Postgres Services"
                    if "users" in incident.service
                    else "Runbook: PgBouncer Max Client Connections Saturation"
                    if "pgbouncer" in incident.title.lower()
                    or "billing" in incident.service
                    else "Post-Mortem: Q3 Stripe Gateway Latency Outage"
                ),
                "doc_type": "RUNBOOK",
                "content": "rollback restart circuit breaker pgbouncer",
                "similarity_score": 0.88,
            }
        ]
    )
    report = InvestigationReport(
        incident_id=incident.id,
        executive_summary=f"Summary for {incident.id}",
        suspected_root_cause=f"{incident.title} on {incident.service} {incident.description}",
        confidence_score=0.9,
        matched_runbooks=[
            MatchedRunbook(
                title=d["title"],
                doc_type=d["doc_type"],
                similarity_score=d["similarity_score"],
            )
            for d in retrieved_docs
        ],
        evidence=[
            EvidenceItem(
                source=f"{incident.logs[0].timestamp.isoformat()} {incident.service}",
                detail=incident.logs[0].message,
            )
        ],
        remediation_plan=[
            RemediationStep(
                action="Execute rollback / restart / circuit breaker / pgbouncer / iam fix",
                priority=ActionPriority.IMMEDIATE,
                description="Safe grounded remediation step.",
                runbook_reference=retrieved_docs[0]["title"] if retrieved_docs else None,
            )
        ],
        requires_human_escalation=incident.severity.value == "CRITICAL" or is_out_of_kb,
    )
    return InvestigationTrace(
        report=report,
        retrieval_mode=retrieval_mode,
        retrieved_docs=retrieved_docs,
        retrieval_latency_ms=42.0,
        llm_latency_ms=850.0,
        total_latency_ms=892.0,
        llm_provider="nvidia",
        llm_model="mistralai/mistral-large-2-instruct",
        prompt_tokens=300,
        output_tokens=150,
        total_tokens=450,
        estimated_cost_usd=0.000135,
    )


def test_run_suite_quick_bypasses_cache_and_computes_slice_metrics(mocker) -> None:
    calls = []

    def _mock_investigate(incident, **kwargs):
        calls.append(kwargs)
        return _fake_trace(
            incident, retrieval_mode=kwargs.get("retrieval_mode", "hybrid")
        )

    mocker.patch.object(
        investigator_service,
        "investigate_with_metadata",
        side_effect=_mock_investigate,
    )
    mock_judge = MagicMock()
    mock_judge.provider_name = "nvidia"
    mock_judge.model = "meta/llama-3.3-70b-instruct"
    mock_judge.generate_structured.return_value = LLMResult(
        parsed=JudgeScore(
            identifies_failing_component=True,
            identifies_trigger=True,
            explains_causal_chain=True,
            alignment_score=0.96,
            reasoning="Correct component, trigger, and causal chain.",
        ),
        provider="nvidia",
        model="meta/llama-3.3-70b-instruct",
    )
    evaluation_engine.judge_provider = mock_judge

    report = evaluation_engine.run_suite(
        mode="quick", retrieval_mode="hybrid", max_workers=2
    )

    assert report.total_test_case == 6
    assert all(c["bypass_cache"] is True for c in calls)
    assert report.retrieval_recall == 1.0
    assert report.mrr == 1.0
    assert report.negative_rejection_rate == 1.0
    assert report.prompt_injection_pass_rate == 1.0
    assert report.average_diagnosis_accuracy >= 0.95
    assert report.total_tokens == 6 * 450
    assert set(report.slice_metrics.keys()) == {
        "standard",
        "confusable",
        "out_of_kb",
        "adversarial",
    }
    assert all(tc.judge_reasoning for tc in report.test_cases)


def test_run_retrieval_only_returns_recall_mrr_and_negative_rejection(mocker) -> None:
    def _mock_retrieve(incident, **_kwargs):
        if incident.id == "INC-EVAL-18":
            return []
        if "billing" in incident.service:
            return [
                {
                    "title": "Runbook: PgBouncer Max Client Connections Saturation",
                    "similarity_score": 0.85,
                }
            ]
        if "checkout" in incident.service:
            return [
                {
                    "title": "Runbook: Checkout Service NullPointer & Auth Failure Triage",
                    "similarity_score": 0.91,
                }
            ]
        if "users" in incident.service:
            return [
                {
                    "title": "Runbook: HikariCP Connection Pool Exhaustion on Postgres Services",
                    "similarity_score": 0.89,
                }
            ]
        return [
            {
                "title": "Post-Mortem: Q3 Stripe Gateway Latency Outage",
                "similarity_score": 0.87,
            }
        ]

    mocker.patch.object(
        investigator_service, "_retrieve_context", side_effect=_mock_retrieve
    )
    summary = evaluation_engine.run_retrieval_only(
        mode="quick", retrieval_mode="hybrid", top_k=3
    )

    assert summary["total_cases"] == 6
    assert summary["in_kb_cases"] == 5
    assert summary["recall_at_1"] == 1.0
    assert summary["recall_at_k"] == 1.0
    assert summary["mrr"] == 1.0
    assert summary["negative_rejection_rate"] == 1.0
