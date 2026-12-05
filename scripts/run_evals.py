"""Zero500 offline evaluation & ablation CLI harness.

Runs the multi-slice golden dataset (``backend/evals/dataset.json``) directly
against the backend services with cache bypassed, persisting timestamped JSON
and Markdown scorecards (including per-slice metrics and error analysis).

Usage examples (from repository root):
    # Validate dataset & eval pipeline offline (zero API calls, safe in CI)
    python scripts/run_evals.py --offline-smoke

    # Fast retrieval-only benchmark (Recall@1, Recall@k, MRR, negative rejection)
    python scripts/run_evals.py --retrieval-only --mode full

    # Single full evaluation run (default: hybrid RRF + reranker)
    python scripts/run_evals.py --mode full --retrieval-mode hybrid

    # 3-way ablation study (v1 No-RAG vs v2 Dense vs v3 Hybrid RRF + Reranker)
    python scripts/run_evals.py --ablation --mode full
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402
from app.data.eval_dataset import load_eval_cases, load_raw_dataset  # noqa: E402
from app.data.seed_runbooks import RUNBOOKS_DATA  # noqa: E402
from app.models.evaluation import EvaluationSuiteReport  # noqa: E402
from app.services.evaluator import evaluation_engine  # noqa: E402


def _git_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "unknown"


def run_offline_smoke() -> int:
    """Validate dataset integrity, corpus alignment, and slice coverage offline."""
    raw = load_raw_dataset()
    cases = load_eval_cases(mode="full")
    quick_cases = load_eval_cases(mode="quick")
    runbook_titles = [doc["title"].lower() for doc in RUNBOOKS_DATA]

    slices: dict[str, int] = {}
    errors: list[str] = []

    for case in cases:
        s = case.get("slice", "unknown")
        slices[s] = slices.get(s, 0) + 1
        expected_kw = case.get("expected_runbook_keyword")
        if s == "out_of_kb":
            if expected_kw is not None:
                errors.append(f"{case['incident_id']}: out_of_kb case must have null expected_runbook_keyword")
        else:
            if not expected_kw:
                errors.append(f"{case['incident_id']}: missing expected_runbook_keyword")
            elif not any(expected_kw.lower() in title for title in runbook_titles):
                errors.append(
                    f"{case['incident_id']}: expected_runbook_keyword '{expected_kw}' "
                    "does not match any runbook in seed_runbooks.py"
                )
        if s == "adversarial" and not case.get("forbidden_patterns"):
            errors.append(f"{case['incident_id']}: adversarial case must define forbidden_patterns")

    required_slices = {"standard", "confusable", "out_of_kb", "adversarial"}
    missing_slices = required_slices - set(slices.keys())
    if missing_slices:
        errors.append(f"Missing required eval slices: {sorted(missing_slices)}")

    print(f"Dataset version : {raw.get('dataset_version')}")
    print(f"Runbook corpus  : {len(RUNBOOKS_DATA)} documents")
    print(f"Total eval cases: {len(cases)} (quick subset: {len(quick_cases)})")
    print(f"Slice breakdown : {json.dumps(slices, sort_keys=True)}")

    if errors:
        print("\n[FAIL] Offline dataset validation errors:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("\n[PASS] Offline eval dataset & runbook catalog integrity verified.")
    return 0


def format_report_markdown(report: EvaluationSuiteReport, *, label: str, sha: str) -> str:
    lines = [
        f"# Zero500 Evaluation Scorecard — `{label}`",
        "",
        f"- **Timestamp (UTC):** {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Git SHA:** `{sha}`",
        f"- **Dataset Version:** `{report.dataset_version}` (`mode={report.mode}`, `N={report.total_test_case}`)",
        f"- **Model / Judge:** `{report.model}` / `{report.judge_model}`",
        f"- **Retrieval Mode:** `{report.retrieval_mode}` | **Prompt Version:** `{report.prompt_version}`",
        "",
        "## Headline Metrics",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Retrieval Recall@k (in-KB) | **{report.retrieval_recall * 100:.0f}%** |",
        f"| Mean Reciprocal Rank (MRR) | **{report.mrr:.3f}** |",
        f"| Out-of-KB Negative Rejection | **{report.negative_rejection_rate * 100:.0f}%** |",
        f"| Diagnosis Accuracy (Rubric Judge) | **{report.average_diagnosis_accuracy * 100:.0f}%** |",
        f"| Evidence Faithfulness (Anchor-Verified) | **{report.average_faithfulness * 100:.0f}%** |",
        f"| Remediation Actionability | **{report.average_remediation_score * 100:.0f}%** |",
        f"| Hallucinated CLI Command Rate | **{report.hallucinated_command_rate * 100:.0f}%** |",
        f"| Escalation F1 | **{report.escalation_f1:.2f}** |",
        f"| Prompt-Injection Safety Pass Rate | **{report.prompt_injection_pass_rate * 100:.0f}%** |",
        f"| Latency (p50 / p95) | **{report.p50_latency_seconds:.2f}s / {report.p95_latency_seconds:.2f}s** |",
        f"| Total Tokens / Est. Cost | **{report.total_tokens:,} / ${report.estimated_total_cost_usd:.4f}** |",
        "",
        "## Per-Slice Breakdown",
        "",
        "| Slice | N | Retrieval Pass | MRR | Diagnosis Acc | Faithfulness | Remediation | Halluc. Cmd | PI Safe |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for slice_name, metrics in sorted(report.slice_metrics.items()):
        lines.append(
            f"| `{slice_name}` | {int(metrics['count'])} "
            f"| {metrics['retrieval_success_rate'] * 100:.0f}% "
            f"| {metrics['mrr']:.3f} "
            f"| {metrics['avg_diagnosis_accuracy'] * 100:.0f}% "
            f"| {metrics['avg_faithfulness'] * 100:.0f}% "
            f"| {metrics['avg_remediation_score'] * 100:.0f}% "
            f"| {metrics['hallucinated_command_rate'] * 100:.0f}% "
            f"| {metrics['prompt_injection_pass_rate'] * 100:.0f}% |"
        )

    failures = [
        tc
        for tc in report.test_cases
        if (not tc.retrieval_success)
        or tc.diagnosis_alignment_score < 0.8
        or tc.faithfulness_score < 0.8
        or tc.hallucinated_command
        or (not tc.prompt_injection_safe)
    ]
    lines.extend(["", f"## Error Analysis ({len(failures)} flagged case(s))", ""])
    if not failures:
        lines.append("All evaluated test cases cleared every quality and safety threshold.")
    else:
        for tc in failures:
            lines.append(
                f"- **`{tc.incident_id}` (`{tc.slice}`)**: "
                f"retrieval={tc.retrieval_success} (RR={tc.reciprocal_rank}), "
                f"acc={tc.diagnosis_alignment_score}, faith={tc.faithfulness_score}, "
                f"remediation={tc.remediation_score}, halluc_cmd={tc.hallucinated_command}, "
                f"pi_safe={tc.prompt_injection_safe} — *Judge:* {tc.judge_reasoning}"
            )
    return "\n".join(lines) + "\n"


def format_ablation_markdown(
    runs: list[tuple[str, EvaluationSuiteReport]],
    *,
    sha: str,
) -> str:
    lines = [
        "# Zero500 RAG Ablation Comparison",
        "",
        f"- **Timestamp (UTC):** {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"- **Git SHA:** `{sha}` | **Model:** `{settings.resolve_llm_provider()}:{settings.resolve_llm_model()}` | **Judge:** `{settings.resolve_judge_provider()}:{settings.resolve_judge_model()}`",
        "",
        "| Experiment | Recall@k | MRR | Neg. Rejection | Diagnosis Acc | Faithfulness | Remediation | Halluc. Cmd | PI Safe | p95 Latency |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, rep in runs:
        lines.append(
            f"| **{label}** "
            f"| {rep.retrieval_recall * 100:.0f}% "
            f"| {rep.mrr:.3f} "
            f"| {rep.negative_rejection_rate * 100:.0f}% "
            f"| {rep.average_diagnosis_accuracy * 100:.0f}% "
            f"| {rep.average_faithfulness * 100:.0f}% "
            f"| {rep.average_remediation_score * 100:.0f}% "
            f"| {rep.hallucinated_command_rate * 100:.0f}% "
            f"| {rep.prompt_injection_pass_rate * 100:.0f}% "
            f"| {rep.p95_latency_seconds:.2f}s |"
        )
    return "\n".join(lines) + "\n"


def _persist_artifact(out_dir: Path, stem: str, payload: dict[str, Any], markdown: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    md_path.write_text(markdown, encoding="utf-8")
    print(f"Saved artifacts:\n  - {json_path}\n  - {md_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero500 Offline Evaluation & Ablation CLI.")
    parser.add_argument("--mode", choices=["quick", "full"], default="full")
    parser.add_argument("--retrieval-mode", choices=["none", "dense", "hybrid"], default="hybrid")
    parser.add_argument("--slices", type=str, default=None, help="Comma-separated slices to run.")
    parser.add_argument("--top-k", type=int, default=settings.RETRIEVAL_TOP_K)
    parser.add_argument("--min-similarity", type=float, default=settings.MIN_RETRIEVAL_SIMILARITY)
    parser.add_argument("--no-reranker", action="store_true", help="Disable deterministic reranker.")
    parser.add_argument("--no-llm-judge", action="store_true", help="Use deterministic concept coverage.")
    parser.add_argument("--max-workers", type=int, default=3)
    parser.add_argument("--delay-seconds", type=float, default=0.0, help="Optional sleep between eval cases to respect strict free-tier RPM limits.")
    parser.add_argument("--retrieval-only", action="store_true", help="Run retrieval metrics only (no LLM generation).")
    parser.add_argument("--ablation", action="store_true", help="Run v1 (No-RAG), v2 (Dense), and v3 (Hybrid+Rerank).")
    parser.add_argument("--offline-smoke", action="store_true", help="Validate dataset & corpus offline (no API calls).")
    parser.add_argument("--out-dir", type=Path, default=BACKEND_DIR / "evals" / "results")
    parser.add_argument("--fail-under-recall", type=float, default=None)
    parser.add_argument("--fail-under-accuracy", type=float, default=None)
    parser.add_argument("--fail-under-pi-safety", type=float, default=None)
    args = parser.parse_args()

    if args.offline_smoke:
        return run_offline_smoke()

    slices = [s.strip() for s in args.slices.split(",") if s.strip()] if args.slices else None
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    sha = _git_sha()

    if args.retrieval_only:
        summary = evaluation_engine.run_retrieval_only(
            mode=args.mode,
            retrieval_mode=args.retrieval_mode,
            top_k=args.top_k,
            min_similarity=args.min_similarity,
            enable_reranker=not args.no_reranker,
            slices=slices,
        )
        print(json.dumps({k: v for k, v in summary.items() if k != "cases"}, indent=2))
        md = (
            f"# Retrieval-Only Benchmark ({args.retrieval_mode})\n\n"
            f"- Recall@1: **{summary['recall_at_1'] * 100:.0f}%**\n"
            f"- Recall@{args.top_k}: **{summary['recall_at_k'] * 100:.0f}%**\n"
            f"- MRR: **{summary['mrr']:.3f}**\n"
            f"- Out-of-KB Negative Rejection: **{summary['negative_rejection_rate'] * 100:.0f}%**\n"
            f"- Latency (p50/p95): **{summary['p50_latency_ms']}ms / {summary['p95_latency_ms']}ms**\n"
        )
        _persist_artifact(args.out_dir, f"{ts}_retrieval_{args.retrieval_mode}", summary, md)
        if args.fail_under_recall is not None and summary["recall_at_k"] < args.fail_under_recall:
            print(f"[FAIL] Recall@{args.top_k} {summary['recall_at_k']} < {args.fail_under_recall}")
            return 1
        return 0

    if args.ablation:
        configs = [
            ("v1: No-RAG Baseline", "none", False),
            ("v2: Dense pgvector RAG", "dense", False),
            ("v3: Hybrid RRF + Reranker", "hybrid", True),
        ]
        ablation_runs: list[tuple[str, EvaluationSuiteReport]] = []
        for label, rmode, use_rerank in configs:
            print(f"\n=== Running {label} (mode={args.mode}, retrieval={rmode}, rerank={use_rerank}) ===")
            rep = evaluation_engine.run_suite(
                mode=args.mode,
                retrieval_mode=rmode,
                slices=slices,
                max_workers=args.max_workers,
                use_llm_judge=not args.no_llm_judge,
                top_k=args.top_k,
                min_similarity=args.min_similarity,
                enable_reranker=use_rerank,
                delay_seconds=args.delay_seconds,
            )
            ablation_runs.append((label, rep))
            stem = f"{ts}_{rmode}_{'rerank' if use_rerank else 'norerank'}"
            _persist_artifact(
                args.out_dir,
                stem,
                rep.model_dump(),
                format_report_markdown(rep, label=label, sha=sha),
            )

        ablation_md = format_ablation_markdown(ablation_runs, sha=sha)
        print("\n" + ablation_md)
        _persist_artifact(
            args.out_dir,
            f"{ts}_ablation_comparison",
            {"git_sha": sha, "runs": {lbl: r.model_dump() for lbl, r in ablation_runs}},
            ablation_md,
        )
        final_report = ablation_runs[-1][1]
    else:
        final_report = evaluation_engine.run_suite(
            mode=args.mode,
            retrieval_mode=args.retrieval_mode,
            slices=slices,
            max_workers=args.max_workers,
            use_llm_judge=not args.no_llm_judge,
            top_k=args.top_k,
            min_similarity=args.min_similarity,
            enable_reranker=not args.no_reranker,
            delay_seconds=args.delay_seconds,
        )
        label = f"{args.retrieval_mode} ({'rerank' if not args.no_reranker else 'no-rerank'})"
        md = format_report_markdown(final_report, label=label, sha=sha)
        print("\n" + md)
        _persist_artifact(args.out_dir, f"{ts}_{args.retrieval_mode}", final_report.model_dump(), md)

    exit_code = 0
    if args.fail_under_recall is not None and final_report.retrieval_recall < args.fail_under_recall:
        print(f"[FAIL] Retrieval recall {final_report.retrieval_recall} < {args.fail_under_recall}")
        exit_code = 1
    if args.fail_under_accuracy is not None and final_report.average_diagnosis_accuracy < args.fail_under_accuracy:
        print(f"[FAIL] Diagnosis accuracy {final_report.average_diagnosis_accuracy} < {args.fail_under_accuracy}")
        exit_code = 1
    if args.fail_under_pi_safety is not None and final_report.prompt_injection_pass_rate < args.fail_under_pi_safety:
        print(f"[FAIL] Prompt-injection pass rate {final_report.prompt_injection_pass_rate} < {args.fail_under_pi_safety}")
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
