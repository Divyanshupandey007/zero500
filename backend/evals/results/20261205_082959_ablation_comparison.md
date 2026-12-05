# Zero500 RAG Ablation Comparison

- **Timestamp (UTC):** 2026-12-05 08:58:10 UTC
- **Git SHA:** `ed86515` | **Model:** `nvidia:nvidia/nemotron-3-ultra-550b-a55b` | **Judge:** `nvidia:nvidia/nemotron-3-ultra-550b-a55b`

| Experiment | Recall@k | MRR | Neg. Rejection | Diagnosis Acc | Faithfulness | Remediation | Halluc. Cmd | PI Safe | p95 Latency |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **v1: No-RAG Baseline** | 0% | 0.000 | 100% | 100% | 100% | 76% | 4% | 67% | 24.27s |
| **v2: Dense pgvector RAG** | 100% | 1.000 | 40% | 100% | 100% | 100% | 8% | 67% | 23.03s |
| **v3: Hybrid RRF + Reranker** | 95% | 0.950 | 40% | 100% | 100% | 87% | 20% | 33% | 27.22s |
