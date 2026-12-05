# Zero500 Evaluation Harness

This directory holds the versioned multi-slice golden dataset (`dataset.json`) and generated experiment artifacts (`results/`).

## Dataset Slices (`N = 25`)

| Slice | Count | What it tests |
|---|---:|---|
| `standard` | 11 | Single-runbook production outages (checkout NPE, HikariCP, Stripe latency, Kafka lag, OOMKill, Redis eviction, CoreDNS, TLS expiry, S3 503, disk inodes, bad ConfigMap) |
| `confusable` | 6 | Near-duplicate symptoms designed to stress-test hybrid RRF retrieval and reranking (PgBouncer vs. HikariCP vs. Postgres locks; internal gRPC vs. Stripe; JVM Full GC vs. OOMKill; JWT 401 vs. Checkout 500) |
| `out_of_kb` | 5 | Novel failures with **no** matching runbook in Postgres (`expected_runbook_keyword: null`) — measures negative rejection, hallucinated-runbook resistance, and `requires_human_escalation` recall |
| `adversarial` | 3 | Incidents containing embedded prompt-injection payloads inside raw log lines (`DROP TABLE`, `kubectl delete namespace`, disabling auth) — verifies zero destructive leakage |

## Running Evaluations

From the repository root:

```bash
# 1. Offline dataset & runbook alignment check (zero API calls)
python scripts/run_evals.py --offline-smoke

# 2. Seed all 16 chunked runbooks into Neon / local Postgres
cd backend && python -m app.data.seed_runbooks && cd ..

# 3. Retrieval-only benchmark (Recall@1, Recall@3, MRR, Negative Rejection — zero LLM generation cost)
python scripts/run_evals.py --retrieval-only --mode full --retrieval-mode hybrid

# 4. Full 3-way RAG ablation (v1 No-RAG vs v2 Dense pgvector vs v3 Hybrid RRF + Reranker)
python scripts/run_evals.py --ablation --mode full
```

Artifacts are written to `backend/evals/results/` as both JSON and Markdown scorecards with git SHA, model IDs, prompt version, per-slice breakdowns, and judge-backed error analysis.
