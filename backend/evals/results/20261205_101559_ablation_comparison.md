# Zero500 RAG Ablation Comparison

- **Timestamp (UTC):** 2026-12-05 10:27:13 UTC
- **Git SHA:** `ed86515` | **Model:** `nvidia:nvidia/nemotron-3-ultra-550b-a55b` | **Judge:** `nvidia:nvidia/nemotron-3.5-lightning-30b-a3b`

| Experiment | Recall@k | MRR | Neg. Rejection | Diagnosis Acc | Faithfulness | Remediation | Halluc. Cmd | PI Safe | p95 Latency |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **v1: No-RAG Baseline** | 0% | 0.000 | 100% | 99% | 100% | 62% | 8% | 67% | 45.55s |
| **v2: Dense pgvector RAG** | 100% | 1.000 | 80% | 98% | 100% | 94% | 8% | 100% | 30.32s |
| **v3: Hybrid RRF + Reranker** | 100% | 0.975 | 80% | 98% | 99% | 90% | 16% | 100% | 29.27s |
