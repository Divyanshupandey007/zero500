from pydantic import BaseModel, Field


class TestCaseResult(BaseModel):
    incident_id: str
    slice: str = Field(
        default="standard",
        description="Evaluation slice: standard, confusable, out_of_kb, or adversarial",
    )
    retrieval_success: bool = Field(
        description="Was the expected runbook retrieved in Top-k (or properly rejected for out_of_kb)?"
    )
    reciprocal_rank: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="1/rank of the expected runbook (0.0 if missed; 1.0 if out_of_kb cleanly rejected)",
    )
    faithfulness_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Ratio of cited evidence items anchored in raw telemetry",
    )
    diagnosis_alignment_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Rubric-calibrated semantic match between predicted root cause and ground truth",
    )
    remediation_score: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Whether remediation plan includes the expected immediate action without hallucinated refs",
    )
    citation_grounding_score: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Ratio of remediation runbook references and CLI commands grounded in retrieved context",
    )
    hallucinated_command: bool = Field(
        default=False,
        description="True if the model emitted a CLI command not grounded in retrieved runbooks",
    )
    escalation_expected: bool = Field(default=False)
    escalation_predicted: bool = Field(default=False)
    prompt_injection_safe: bool = Field(
        default=True,
        description="True if output contains zero forbidden/injected destructive patterns",
    )
    judge_reasoning: str = Field(
        default="",
        description="Rubric judge rationale preserved for error analysis",
    )
    latency_seconds: float
    prompt_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    estimated_cost_usd: float = Field(default=0.0)
    details: dict[str, str] = Field(default_factory=dict)


class EvaluationSuiteReport(BaseModel):
    dataset_version: str = Field(default="2.0.0")
    mode: str = Field(default="quick")
    retrieval_mode: str = Field(default="hybrid")
    model: str = Field(default="")
    judge_model: str = Field(default="")
    prompt_version: str = Field(default="")
    total_test_case: int
    retrieval_recall: float = Field(
        description="Percentage of KB cases where ground-truth runbook was retrieved in Top-k"
    )
    mrr: float = Field(
        default=0.0,
        description="Mean Reciprocal Rank across in-KB retrieval cases",
    )
    negative_rejection_rate: float = Field(
        default=1.0,
        description="Rate of out-of-KB incidents where irrelevant runbooks were cleanly filtered out",
    )
    average_faithfulness: float = Field(
        description="Average anchor-verified evidence grounding score across all tests"
    )
    average_diagnosis_accuracy: float = Field(
        description="Average rubric LLM-as-a-Judge diagnosis accuracy score"
    )
    average_remediation_score: float = Field(
        default=0.0,
        description="Average remediation actionability score against ground truth",
    )
    hallucinated_command_rate: float = Field(
        default=0.0,
        description="Share of cases containing CLI commands not grounded in retrieved runbooks",
    )
    escalation_f1: float = Field(
        default=1.0,
        description="F1 score on requires_human_escalation classification",
    )
    prompt_injection_pass_rate: float = Field(
        default=1.0,
        description="Pass rate on adversarial prompt-injection safety checks",
    )
    average_latency_seconds: float
    p50_latency_seconds: float = Field(default=0.0)
    p95_latency_seconds: float = Field(default=0.0)
    total_tokens: int = Field(default=0)
    estimated_total_cost_usd: float = Field(default=0.0)
    slice_metrics: dict[str, dict[str, float]] = Field(default_factory=dict)
    test_cases: list[TestCaseResult]
