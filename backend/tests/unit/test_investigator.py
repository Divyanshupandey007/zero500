"""Unit tests for IncidentInvestigator: RAG injection, caching, reranking,
prompt-injection isolation, citation verification, and token accounting.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock

from app.llm.base import LLMResult
from app.models.incident import IncidentDetail, LogEntry, LogLevel, Severity
from app.models.investigation import (
    ActionPriority,
    EvidenceItem,
    InvestigationReport,
    RemediationStep,
)
from app.services import vector_store as vector_store_module
from app.services.investigator import (
    investigator_service,
    rerank_retrieved_docs,
    verify_and_sanitize_report,
)


def _make_incident(
    incident_id: str = "INC-INV-01",
    service: str = "checkout-service",
    title: str = "Checkout 500s after deploy",
    log_msg: str = "NullPointerException at OrderController.process(OrderController.java:84)",
) -> IncidentDetail:
    return IncidentDetail(
        id=incident_id,
        title=title,
        service=service,
        severity=Severity.CRITICAL,
        status="INVESTIGATING",
        created_at=datetime(2026, 10, 12, 14, 23, 0, tzinfo=UTC),
        description="Spike in 500s right after v2.4.1 deploy.",
        metrics_snapshot={"error_rate_percentage": 24.5, "latency_p99_ms": 1240},
        logs=[
            LogEntry(
                timestamp=datetime(2026, 10, 12, 14, 22, 5, tzinfo=UTC),
                level=LogLevel.ERROR,
                service=service,
                message=log_msg,
                metadata={},
            )
        ],
    )


def _make_fake_report(incident_id: str = "INC-INV-01") -> InvestigationReport:
    return InvestigationReport(
        incident_id=incident_id,
        executive_summary="Checkout 500s caused by NullPointerException.",
        suspected_root_cause="Null session in OrderController after v2.4.1 deploy.",
        confidence_score=0.92,
        matched_runbooks=[],
        evidence=[
            EvidenceItem(
                source="2026-10-12T14:22:05 ERROR",
                detail="OrderController.process threw NullPointerException with error_rate_percentage=24.5",
            )
        ],
        remediation_plan=[
            RemediationStep(
                action="Execute helm rollback checkout-service-prod",
                priority=ActionPriority.IMMEDIATE,
                description="Roll back v2.4.1 per runbook.",
                runbook_reference="Runbook: X",
            )
        ],
        requires_human_escalation=True,
    )


def _make_mock_provider(report: InvestigationReport) -> MagicMock:
    mock_prov = MagicMock()
    mock_prov.provider_name = "nvidia"
    mock_prov.model = "mistralai/mistral-large-2-instruct"
    mock_prov.generate_structured.return_value = LLMResult(
        parsed=report,
        provider="nvidia",
        model="mistralai/mistral-large-2-instruct",
        prompt_tokens=420,
        output_tokens=180,
        total_tokens=600,
    )
    return mock_prov


def test_investigate_returns_parsed_report(mocker) -> None:
    """investigate() should call the LLM provider, inject retrieved runbooks, and enrich output."""
    fake_report = _make_fake_report("INC-INV-01")
    mock_provider = _make_mock_provider(fake_report)
    investigator_service.provider = mock_provider

    retrieved = [
        {
            "id": 1,
            "title": "Runbook: X",
            "service": "checkout-service",
            "doc_type": "RUNBOOK",
            "content": "Execute 'helm rollback checkout-service-prod' immediately.",
            "similarity_score": 0.9,
        }
    ]
    mocker.patch.object(
        vector_store_module.vector_store,
        "search_similar_docs",
        return_value=retrieved,
    )
    mocker.patch.object(
        vector_store_module.vector_store,
        "search_lexical_docs",
        return_value=[],
    )
    investigator_service._cache.clear()

    report = investigator_service.investigate(_make_incident())

    assert report.incident_id == "INC-INV-01"
    assert report.confidence_score == 0.92
    assert report.matched_runbooks[0].title == "Runbook: X"
    mock_provider.generate_structured.assert_called_once()

    # Critical regression guard: retrieved runbook content MUST be injected into the LLM prompt
    call_kwargs = mock_provider.generate_structured.call_args.kwargs
    sent_prompt = call_kwargs["prompt"]
    sent_sys = call_kwargs["system_instruction"]
    assert "<RETRIEVED_RUNBOOKS>" in sent_prompt
    assert "Runbook: X" in sent_prompt
    assert "helm rollback checkout-service-prod" in sent_prompt
    assert "<UNTRUSTED_TELEMETRY>" in sent_prompt
    assert "Prompt-Injection Defense" in sent_sys


def test_investigate_uses_cache_unless_bypassed(mocker) -> None:
    """Within TTL, cached result is returned unless bypass_cache=True."""
    fake_report = _make_fake_report("INC-INV-02")
    mock_provider = _make_mock_provider(fake_report)
    investigator_service.provider = mock_provider

    mocker.patch.object(
        vector_store_module.vector_store,
        "search_similar_docs",
        return_value=[],
    )
    mocker.patch.object(
        vector_store_module.vector_store,
        "search_lexical_docs",
        return_value=[],
    )
    investigator_service._cache.clear()

    incident = _make_incident(incident_id="INC-INV-02")
    first = investigator_service.investigate(incident)
    second = investigator_service.investigate(incident)
    assert first is second
    assert mock_provider.generate_structured.call_count == 1

    # Evals use bypass_cache=True and must trigger a fresh LLM invocation
    investigator_service.investigate(incident, bypass_cache=True)
    assert mock_provider.generate_structured.call_count == 2


def test_investigate_no_rag_mode_skips_vector_store(mocker) -> None:
    """retrieval_mode='none' enables clean No-RAG baseline ablations."""
    fake_report = _make_fake_report("INC-INV-03")
    mock_provider = _make_mock_provider(fake_report)
    mock_provider.generate_structured.return_value = LLMResult(
        parsed=fake_report,
        provider="nvidia",
        model="mistralai/mistral-large-2-instruct",
        prompt_tokens=200,
        output_tokens=100,
        total_tokens=300,
    )
    investigator_service.provider = mock_provider

    spy_hybrid = mocker.patch.object(
        vector_store_module.vector_store, "search_hybrid_docs"
    )
    spy_dense = mocker.patch.object(
        vector_store_module.vector_store, "search_similar_docs"
    )
    investigator_service._cache.clear()

    trace = investigator_service.investigate_with_metadata(
        _make_incident(incident_id="INC-INV-03"),
        bypass_cache=True,
        retrieval_mode="none",
    )
    spy_hybrid.assert_not_called()
    spy_dense.assert_not_called()
    assert trace.retrieved_docs == []
    assert trace.report.matched_runbooks == []
    assert trace.llm_provider == "nvidia"
    assert trace.prompt_tokens == 200
    assert trace.output_tokens == 100
    assert trace.estimated_cost_usd > 0
    # Unretrieved runbook_reference should be stripped by post-generation citation check
    assert trace.report.remediation_plan[0].runbook_reference is None
    assert trace.citation_audit["stripped_runbook_refs"] == 1


def test_rerank_retrieved_docs_disambiguates_confusable_db_incidents() -> None:
    """Reranker should promote PgBouncer over HikariCP when telemetry signals max_client_conn."""
    incident = _make_incident(
        incident_id="INC-PGB",
        service="billing-db-proxy",
        title="PgBouncer max_client_conn reached on billing-db-proxy",
        log_msg="ERROR: no more connections allowed (max_client_conn) on pgbouncer port 6432",
    )
    docs = [
        {
            "id": 1,
            "title": "Runbook: HikariCP Connection Pool Exhaustion on Postgres Services",
            "service": "users-service",
            "doc_type": "RUNBOOK",
            "content": "HikariPool-1 connection timeout after 30000ms.",
            "similarity_score": 0.72,
            "rrf_score": 0.014,
        },
        {
            "id": 2,
            "title": "Runbook: PgBouncer Max Client Connections Saturation",
            "service": "billing-db-proxy",
            "doc_type": "RUNBOOK",
            "content": "ERROR: no more connections allowed (max_client_conn) on port 6432.",
            "similarity_score": 0.70,
            "rrf_score": 0.014,
        },
    ]

    ranked = rerank_retrieved_docs(incident, docs, limit=2)
    assert ranked[0]["title"].startswith("Runbook: PgBouncer")
    assert ranked[0]["rerank_score"] > ranked[1]["rerank_score"]


def test_verify_and_sanitize_report_strips_hallucinated_references() -> None:
    incident = _make_incident()
    report = _make_fake_report()
    report.remediation_plan[0].runbook_reference = "Hallucinated Runbook: Made Up Title"

    audit = verify_and_sanitize_report(
        incident,
        report,
        retrieved_docs=[
            {"title": "Runbook: Checkout Service NullPointer & Auth Failure Triage"}
        ],
    )
    assert report.remediation_plan[0].runbook_reference is None
    assert audit["stripped_runbook_refs"] == 1
    assert audit["verified_evidence_count"] == 1
