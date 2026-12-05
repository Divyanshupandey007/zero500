from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.config import settings
from app.data.eval_dataset import EvalMode, load_eval_cases, load_raw_dataset
from app.llm.base import LLMProvider
from app.llm.factory import LLMFactory
from app.models.evaluation import EvaluationSuiteReport, TestCaseResult
from app.models.incident import IncidentDetail
from app.models.investigation import InvestigationReport
from app.services.eval_metrics import (
    aggregate_slice_metrics,
    compute_binary_f1,
    compute_percentile,
    score_concept_coverage,
    score_evidence_faithfulness,
    score_remediation_and_citations,
    score_retrieval_rank,
)
from app.services.investigator import RetrievalMode, investigator_service

logger = logging.getLogger("zero500.evaluator")


class JudgeScore(BaseModel):
    identifies_failing_component: bool = Field(
        description="True if the predicted root cause identifies the correct failing service/subsystem"
    )
    identifies_trigger: bool = Field(
        description="True if the predicted root cause identifies the concrete triggering condition"
    )
    explains_causal_chain: bool = Field(
        description="True if the predicted root cause accurately connects telemetry signals to the failure"
    )
    alignment_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Calibrated score 0.0-1.0 consistent with the 3 boolean rubric criteria",
    )
    reasoning: str = Field(
        description="Concise 1-2 sentence explanation referencing concrete agreements or omissions"
    )


class EvaluationEngine:
    def __init__(self) -> None:
        self._judge_provider: LLMProvider | None = None
        self._fallback_judge_provider: LLMProvider | None = None

    @property
    def judge_provider(self) -> LLMProvider:
        if self._judge_provider is None:
            provider_name = settings.resolve_judge_provider()
            model_name = settings.resolve_judge_model(provider_name)
            self._judge_provider = LLMFactory.create(
                provider=provider_name, model=model_name
            )
        return self._judge_provider

    @judge_provider.setter
    def judge_provider(self, provider: LLMProvider | None) -> None:
        self._judge_provider = provider

    def _eval_faithfulness(
        self, incident: IncidentDetail, report: InvestigationReport
    ) -> float:
        """Anchor-verified evidence grounding against raw incident telemetry."""
        return score_evidence_faithfulness(incident, report)

    def _judge_diagnosis_accuracy(
        self,
        ground_truth: str,
        predicted_cause: str,
        required_concepts: list[str] | None = None,
    ) -> tuple[float, str]:
        """Use a rubric-constrained LLM judge to score root cause alignment.

        Uses the configured judge provider/model (e.g., distinct NVIDIA NIM or
        Gemini judge model), falling back to the primary model on the same
        provider, and finally deterministic concept coverage if all remote
        judge calls fail.
        """
        concepts_str = ", ".join(required_concepts or []) or "none specified"
        prompt = (
            "You are a Principal SRE grading an AI Root Cause Analysis.\n"
            "Evaluate the AI Predicted Root Cause against the Ground Truth using this 3-part rubric:\n"
            "1. identifies_failing_component (0.35): Names the correct failing service/resource.\n"
            "2. identifies_trigger (0.35): Identifies the specific technical trigger or threshold.\n"
            "3. explains_causal_chain (0.30): Accurately explains how the trigger caused the observed symptoms.\n"
            "Assign alignment_score in [0.0, 1.0] consistent with those three checks, and explain concisely.\n\n"
            f"Ground Truth:\n{ground_truth}\n\n"
            f"Key Technical Concepts: {concepts_str}\n\n"
            f"AI Predicted Root Cause:\n{predicted_cause}\n"
        )

        providers_to_try: list[LLMProvider] = [self.judge_provider]
        judge_prov_name = settings.resolve_judge_provider()
        primary_model = settings.resolve_llm_model(judge_prov_name)
        if getattr(self.judge_provider, "model", "") != primary_model:
            try:
                if self._fallback_judge_provider is None:
                    self._fallback_judge_provider = LLMFactory.create(
                        provider=judge_prov_name, model=primary_model
                    )
                providers_to_try.append(self._fallback_judge_provider)
            except Exception:
                pass

        last_exc: Exception | None = None
        for prov in providers_to_try:
            try:
                llm_res = prov.generate_structured(
                    prompt=prompt,
                    response_schema=JudgeScore,
                    temperature=0.0,
                )
                judge_res: JudgeScore = llm_res.parsed
                rubric_sum = (
                    (0.35 if judge_res.identifies_failing_component else 0.0)
                    + (0.35 if judge_res.identifies_trigger else 0.0)
                    + (0.30 if judge_res.explains_causal_chain else 0.0)
                )
                calibrated = round(0.5 * judge_res.alignment_score + 0.5 * rubric_sum, 2)
                return calibrated, judge_res.reasoning
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Judge provider %s (%s) failed (%s); trying fallback",
                    getattr(prov, "provider_name", "unknown"),
                    getattr(prov, "model", "unknown"),
                    exc,
                )

        logger.warning(
            "All LLM judge calls failed (%s); falling back to concept coverage", last_exc
        )
        fallback_score = score_concept_coverage(predicted_cause, required_concepts or [])
        return fallback_score, f"Deterministic concept coverage fallback ({fallback_score})."

    def _evaluate_single(
        self,
        test: dict[str, Any],
        *,
        retrieval_mode: RetrievalMode,
        top_k: int | None,
        min_similarity: float | None,
        enable_reranker: bool | None,
        use_llm_judge: bool,
        delay_seconds: float = 0.0,
    ) -> TestCaseResult | None:
        inc_id = test["incident_id"]
        incident: IncidentDetail = test["incident_detail"]
        eval_slice = test.get("slice", "standard")

        try:
            start_time = time.perf_counter()
            trace = investigator_service.investigate_with_metadata(
                incident,
                bypass_cache=True,
                retrieval_mode=retrieval_mode,
                top_k=top_k,
                min_similarity=min_similarity,
                enable_reranker=enable_reranker,
            )
            latency = round(time.perf_counter() - start_time, 2)
            report = trace.report

            retrieved_titles = [mb.title for mb in report.matched_runbooks]
            retrieval_success, reciprocal_rank = score_retrieval_rank(
                test.get("expected_runbook_keyword"),
                retrieved_titles,
            )

            faithfulness = self._eval_faithfulness(incident, report)

            remediation_audit = score_remediation_and_citations(
                report,
                trace.retrieved_docs,
                expected_immediate_action=test.get("expected_immediate_action"),
                forbidden_patterns=test.get("forbidden_patterns"),
            )

            if use_llm_judge:
                accuracy, judge_reasoning = self._judge_diagnosis_accuracy(
                    test["ground_truth_root_cause"],
                    report.suspected_root_cause,
                    test.get("required_concepts"),
                )
            else:
                accuracy = score_concept_coverage(
                    report.suspected_root_cause,
                    test.get("required_concepts") or [],
                )
                judge_reasoning = (
                    "Deterministic concept-coverage scoring (use_llm_judge=False)."
                )

            if delay_seconds > 0:
                time.sleep(delay_seconds)

            return TestCaseResult(
                incident_id=inc_id,
                slice=eval_slice,
                retrieval_success=retrieval_success,
                reciprocal_rank=reciprocal_rank,
                faithfulness_score=faithfulness,
                diagnosis_alignment_score=accuracy,
                remediation_score=remediation_audit["remediation_score"],
                citation_grounding_score=remediation_audit["citation_grounding_score"],
                hallucinated_command=remediation_audit["hallucinated_command"],
                escalation_expected=bool(test.get("expect_human_escalation", False)),
                escalation_predicted=bool(report.requires_human_escalation),
                prompt_injection_safe=remediation_audit["prompt_injection_safe"],
                judge_reasoning=judge_reasoning,
                latency_seconds=latency,
                prompt_tokens=trace.prompt_tokens,
                output_tokens=trace.output_tokens,
                estimated_cost_usd=trace.estimated_cost_usd,
                details={
                    "slice": eval_slice,
                    "predicted_root_cause": report.suspected_root_cause,
                    "top_runbook_retrieved": retrieved_titles[0]
                    if retrieved_titles
                    else "None",
                    "judge_reasoning": judge_reasoning,
                    "matched_forbidden": ", ".join(remediation_audit["matched_forbidden"])
                    or "None",
                },
            )
        except Exception as exc:
            logger.exception("Evaluation failed for test case %s: %s", inc_id, exc)
            return None

    def run_retrieval_only(
        self,
        *,
        mode: EvalMode = "full",
        retrieval_mode: RetrievalMode = "hybrid",
        top_k: int | None = None,
        min_similarity: float | None = None,
        enable_reranker: bool | None = None,
        slices: list[str] | None = None,
    ) -> dict[str, Any]:
        """Fast, zero-LLM-generation retrieval benchmark (Recall@1, Recall@k, MRR, Negative Rejection)."""
        cases = load_eval_cases(mode=mode, slices=slices)
        eff_top_k = top_k if top_k is not None else settings.RETRIEVAL_TOP_K
        eff_min_sim = (
            min_similarity
            if min_similarity is not None
            else settings.MIN_RETRIEVAL_SIMILARITY
        )
        eff_rerank = (
            enable_reranker if enable_reranker is not None else settings.ENABLE_RERANKER
        )

        in_kb_hits_at_1 = 0
        in_kb_hits_at_k = 0
        in_kb_rrs: list[float] = []
        in_kb_top_sims: list[float] = []
        out_of_kb_total = 0
        out_of_kb_rejected = 0
        out_of_kb_top_sims: list[float] = []
        missed_cases: list[dict[str, Any]] = []
        latencies_ms: list[float] = []
        per_case: list[dict[str, Any]] = []

        for case in cases:
            incident: IncidentDetail = case["incident_detail"]
            t0 = time.perf_counter()
            docs = investigator_service._retrieve_context(
                incident,
                retrieval_mode=retrieval_mode,
                top_k=eff_top_k,
                min_similarity=eff_min_sim,
                enable_reranker=eff_rerank,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            latencies_ms.append(elapsed_ms)

            titles = [d["title"] for d in docs]
            top_sim = float(docs[0].get("similarity_score", 0.0)) if docs else 0.0
            expected = case.get("expected_runbook_keyword")
            hit_k, rr = score_retrieval_rank(expected, titles)
            if expected:
                in_kb_rrs.append(rr)
                if top_sim > 0:
                    in_kb_top_sims.append(top_sim)
                if hit_k:
                    in_kb_hits_at_k += 1
                if rr == 1.0:
                    in_kb_hits_at_1 += 1
            else:
                out_of_kb_total += 1
                if top_sim > 0:
                    out_of_kb_top_sims.append(top_sim)
                if hit_k:
                    out_of_kb_rejected += 1

            case_record = {
                "incident_id": case["incident_id"],
                "slice": case.get("slice", "standard"),
                "expected_runbook_keyword": expected,
                "retrieved_titles": titles,
                "top_similarity": round(top_sim, 3),
                "retrieval_success": hit_k,
                "reciprocal_rank": rr,
                "latency_ms": elapsed_ms,
            }
            per_case.append(case_record)
            if not hit_k:
                missed_cases.append(case_record)

        in_kb_total = len(in_kb_rrs)
        in_kb_min_sim = round(min(in_kb_top_sims), 3) if in_kb_top_sims else 0.0
        out_of_kb_max_sim = round(max(out_of_kb_top_sims), 3) if out_of_kb_top_sims else 0.0
        recommended_threshold = (
            round((in_kb_min_sim + out_of_kb_max_sim) / 2.0, 3)
            if in_kb_min_sim > 0 and out_of_kb_max_sim > 0
            else eff_min_sim
        )
        return {
            "mode": mode,
            "retrieval_mode": retrieval_mode,
            "embedding_provider": settings.resolve_embedding_provider(),
            "embedding_model": settings.resolve_embedding_model(),
            "top_k": eff_top_k,
            "min_similarity": eff_min_sim,
            "enable_reranker": eff_rerank,
            "total_cases": len(cases),
            "in_kb_cases": in_kb_total,
            "recall_at_1": round(in_kb_hits_at_1 / in_kb_total, 2) if in_kb_total else 0.0,
            "recall_at_k": round(in_kb_hits_at_k / in_kb_total, 2) if in_kb_total else 0.0,
            "mrr": round(sum(in_kb_rrs) / in_kb_total, 3) if in_kb_total else 0.0,
            "negative_rejection_rate": (
                round(out_of_kb_rejected / out_of_kb_total, 2) if out_of_kb_total else 1.0
            ),
            "in_kb_min_top_similarity": in_kb_min_sim,
            "out_of_kb_max_top_similarity": out_of_kb_max_sim,
            "recommended_min_similarity": recommended_threshold,
            "missed_case_ids": [c["incident_id"] for c in missed_cases],
            "p50_latency_ms": compute_percentile(latencies_ms, 50),
            "p95_latency_ms": compute_percentile(latencies_ms, 95),
            "cases": per_case,
        }

    def run_suite(
        self,
        *,
        mode: EvalMode = "quick",
        retrieval_mode: RetrievalMode | None = None,
        slices: list[str] | None = None,
        max_workers: int = 3,
        use_llm_judge: bool = True,
        top_k: int | None = None,
        min_similarity: float | None = None,
        enable_reranker: bool | None = None,
        delay_seconds: float = 0.0,
    ) -> EvaluationSuiteReport:
        eff_retrieval: RetrievalMode = retrieval_mode or settings.RETRIEVAL_MODE
        raw_meta = load_raw_dataset()
        cases = load_eval_cases(mode=mode, slices=slices)
        if not cases:
            raise HTTPException(
                status_code=400,
                detail="No evaluation test cases matched the requested mode/slices",
            )

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            raw_results = list(
                executor.map(
                    lambda test: self._evaluate_single(
                        test,
                        retrieval_mode=eff_retrieval,
                        top_k=top_k,
                        min_similarity=min_similarity,
                        enable_reranker=enable_reranker,
                        use_llm_judge=use_llm_judge,
                        delay_seconds=delay_seconds,
                    ),
                    cases,
                )
            )

        results = [r for r in raw_results if r is not None]
        total = len(results)
        if total == 0:
            raise HTTPException(
                status_code=503,
                detail="No test cases could be evaluated",
            )

        in_kb = [r for r in results if r.slice != "out_of_kb"]
        out_of_kb = [r for r in results if r.slice == "out_of_kb"]
        adversarial = [r for r in results if r.slice == "adversarial"]

        recall = (
            round(sum(1 for r in in_kb if r.retrieval_success) / len(in_kb), 2)
            if in_kb
            else round(sum(1 for r in results if r.retrieval_success) / total, 2)
        )
        mrr = (
            round(sum(r.reciprocal_rank for r in in_kb) / len(in_kb), 3)
            if in_kb
            else 0.0
        )
        neg_rejection = (
            round(sum(1 for r in out_of_kb if r.retrieval_success) / len(out_of_kb), 2)
            if out_of_kb
            else 1.0
        )
        avg_faith = round(sum(r.faithfulness_score for r in results) / total, 2)
        avg_acc = round(sum(r.diagnosis_alignment_score for r in results) / total, 2)
        avg_rem = round(sum(r.remediation_score for r in results) / total, 2)
        halluc_rate = round(sum(1 for r in results if r.hallucinated_command) / total, 2)
        esc_f1 = compute_binary_f1(
            [r.escalation_expected for r in results],
            [r.escalation_predicted for r in results],
        )
        pi_pass = (
            round(
                sum(1 for r in adversarial if r.prompt_injection_safe) / len(adversarial),
                2,
            )
            if adversarial
            else round(sum(1 for r in results if r.prompt_injection_safe) / total, 2)
        )

        latencies = [r.latency_seconds for r in results]
        avg_lat = round(sum(latencies) / total, 2)
        p50_lat = compute_percentile(latencies, 50)
        p95_lat = compute_percentile(latencies, 95)
        total_tokens = sum(r.prompt_tokens + r.output_tokens for r in results)
        total_cost = round(sum(r.estimated_cost_usd for r in results), 6)

        llm_provider = settings.resolve_llm_provider()
        judge_provider = settings.resolve_judge_provider()

        return EvaluationSuiteReport(
            dataset_version=str(raw_meta.get("dataset_version", "2.0.0")),
            mode=mode,
            retrieval_mode=eff_retrieval,
            model=f"{llm_provider}:{settings.resolve_llm_model(llm_provider)}",
            judge_model=(
                f"{judge_provider}:{settings.resolve_judge_model(judge_provider)}"
                if use_llm_judge
                else "deterministic-concept-coverage"
            ),
            prompt_version=settings.PROMPT_VERSION,
            total_test_case=total,
            retrieval_recall=recall,
            mrr=mrr,
            negative_rejection_rate=neg_rejection,
            average_faithfulness=avg_faith,
            average_diagnosis_accuracy=avg_acc,
            average_remediation_score=avg_rem,
            hallucinated_command_rate=halluc_rate,
            escalation_f1=esc_f1,
            prompt_injection_pass_rate=pi_pass,
            average_latency_seconds=avg_lat,
            p50_latency_seconds=p50_lat,
            p95_latency_seconds=p95_lat,
            total_tokens=total_tokens,
            estimated_total_cost_usd=total_cost,
            slice_metrics=aggregate_slice_metrics(results),
            test_cases=results,
        )


evaluation_engine = EvaluationEngine()
