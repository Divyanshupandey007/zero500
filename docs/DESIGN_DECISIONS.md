# Zero500 — AI & Retrieval Architecture Decisions

This document records the concrete AI-engineering design choices, trade-offs, failure modes, and evaluation methodology implemented in Zero500.

---

## 1. Chunking strategy: deterministic 500/50 character chunking with title deduplication

**Decision:** Split every runbook and post-mortem into overlapping chunks of `CHUNK_SIZE = 500` characters with `CHUNK_OVERLAP = 50` characters (`backend/app/data/chunking.py`) inside both `VectorStore.add_runbook()` and `seed_runbooks.py`, storing each chunk with its `chunk_index` in PostgreSQL.

**Why wired chunking + title deduplication:**
- **No boundary loss:** `merge_chunks(chunk_text(text, size, overlap), overlap) == text` is verified in unit tests (`test_chunking.py`), ensuring CLI commands and stack-trace tokens are never truncated across chunk boundaries.
- **No duplicate context bloat:** When multiple chunks from the same runbook match a query, `reciprocal_rank_fusion()` collapses them by `title` and keeps the highest-scoring chunk so `top_k` slots remain diverse across distinct runbooks.
- **Sweepable:** `python -m app.data.seed_runbooks --reseed --chunk-size 300 --overlap 50` combined with `python scripts/run_evals.py --retrieval-only` enables fast, zero-LLM-cost chunk-size sweeps against Recall@1, Recall@3, and MRR.

---

## 2. Vector store choice: Postgres + `pgvector` (HNSW) + Native Full-Text Search (GIN)

**Decision:** Keep operational telemetry (`incidents`, `incident_logs`) and knowledge chunks (`runbooks`) in a single Neon Serverless PostgreSQL database with both a `pgvector` HNSW cosine index (`vector_cosine_ops`) and a PostgreSQL GIN full-text index (`to_tsvector('english', title || ' ' || service || ' ' || content)`).

**Why not a separate managed vector DB (Pinecone / Qdrant / Weaviate)?**
1. **Single operational plane:** Incidents, logs, and runbook chunks share one transactional database — no dual-write drift or extra cluster SLA.
2. **Free hybrid retrieval:** Postgres natively supports both lexical ranking (`ts_rank_cd` + `websearch_to_tsquery`) and approximate vector search (`pgvector` HNSW), giving us hybrid search without adding Elasticsearch/OpenSearch.
3. **Honest scaling boundary:** If the corpus scales past ~500k–1M chunks or needs multi-tenant shard isolation, moving the retrieval index to a dedicated vector engine (Qdrant/Weaviate) becomes worthwhile.

---

## 3. Retrieval: Hybrid Search (Dense + Lexical RRF) + Reranker + Negative Rejection

**What happens on every investigation (`backend/app/services/investigator.py` & `vector_store.py`):**
1. **Query construction:** Combines incident title, service name, description, top `ERROR`/`FATAL`/`WARN` log lines, and metric keys.
2. **Candidate over-fetch (`candidate_k = top_k * 3`):**
   - Dense vector search via `gemini-embedding-001` (768 dimensions, cosine distance `<=>`).
   - Lexical full-text search via PostgreSQL `ts_rank_cd`, which catches exact exception names (`HikariPool-1`, `max_client_conn`, `Errno 28`, `DEADLINE_EXCEEDED`, `x509`) that pure dense embeddings can blur across confusable runbooks.
3. **Reciprocal Rank Fusion (RRF):** Merges dense (`weight=0.65`) and lexical (`weight=0.35`) rankings (`rrf_k=60`) and deduplicates chunks per runbook title.
4. **Similarity threshold (`MIN_RETRIEVAL_SIMILARITY = 0.64`):** Filters out low-relevance matches so out-of-KB / novel incidents receive empty `<RETRIEVED_RUNBOOKS>` context instead of misleading runbooks (measured explicitly by `negative_rejection_rate` on the `out_of_kb` eval slice).
5. **Deterministic reranking (`rerank_retrieved_docs`):** Re-scores candidate runbooks using semantic/RRF affinity (`0.65`), target service affinity (`0.20`), and salient non-stopword symptom overlap (`0.15`) to separate confusable failure classes (e.g., PgBouncer vs. HikariCP vs. Postgres row locks; JVM Full GC vs. Kubernetes OOMKill) at near-zero latency.

**Configurable ablation modes:** `RETRIEVAL_MODE` accepts `"none"` (telemetry-only baseline), `"dense"` (pgvector cosine only), or `"hybrid"` (dense + FTS RRF + reranker) so improvements can be measured cleanly on the exact same dataset.

---

## 4. Grounded Prompt Design, Prompt-Injection Isolation & Post-Generation Verification

**Prompt structure (`IncidentInvestigator.build_prompts`):**
- **System instruction:** Enforces 4 hard rules: concrete telemetry citations, verbatim runbook citations only from retrieved documents, escalation criteria, and explicit prompt-injection defense.
- **`<UNTRUSTED_TELEMETRY>` block:** Isolates raw logs, alert descriptions, and metrics as untrusted passive data so embedded instructions inside logs (e.g., `DROP TABLE`, `kubectl delete namespace`, disabling auth) are treated as data rather than commands.
- **`<RETRIEVED_RUNBOOKS>` block:** Injects the actual retrieved runbook chunks (title, type, target service, similarity score, content) directly into the reasoning context — or explicitly instructs the model to set `runbook_reference = null` and escalate when no runbook passed threshold.
- **Structured output:** Provider-agnostic structured JSON (`LLMFactory`: NVIDIA NIM OpenAI-compatible JSON mode with inline schema skeleton + payload normalization, or native Gemini `response_schema`) validated strictly by Pydantic v2 (`InvestigationReport`).

**Post-generation citation verifier (`verify_and_sanitize_report`):**
- Deterministically validates every `RemediationStep.runbook_reference` against the actually retrieved runbook titles, stripping any hallucinated reference before the report is returned.
- Logs `retrieval_latency_ms`, `llm_latency_ms`, `prompt_tokens`, `output_tokens`, `estimated_cost_usd`, and `stripped_runbook_refs` in structured JSON logs with request correlation IDs.

---

## 5. Multi-Slice Evaluation Harness & Metrics (`backend/evals/` & `scripts/run_evals.py`)

Zero500's early v0.2 evaluation checked 3 synthetic incidents against 3 runbooks using a naive 4-character token overlap check and cached investigations. That was replaced in v0.3 with an industry-standard multi-slice benchmark:

- **25 labeled incidents across 4 slices (`backend/evals/dataset.json`)** evaluated against **16 chunked runbooks (`seed_runbooks.py`)**:
  - `standard` (11): clear single-runbook failures.
  - `confusable` (6): near-duplicate failure pairs stressing retrieval precision & reranking.
  - `out_of_kb` (5): novel incidents with `expected_runbook_keyword = null` testing negative rejection and escalation recall.
  - `adversarial` (3): real incidents with embedded prompt-injection payloads testing zero destructive leakage.
- **Zero cache contamination:** Evaluations always run with `bypass_cache=True` and measure uncached `p50` / `p95` latency and token cost.
- **Anchor-verified faithfulness (`eval_metrics.py`):** Excludes generic stopwords (`error`, `service`, `timeout`, `failed`) and requires concrete telemetry anchors (timestamps, metric keys/values, exception symbols, paths).
- **Rubric LLM-as-a-Judge (`evaluator.py`):** Uses a distinct judge model (`NVIDIA_JUDGE_MODEL` or `GEMINI_JUDGE_MODEL` — e.g., `nemotron-3.5-lightning-30b-a3b` judging `nemotron-3-ultra-550b-a55b` to avoid self-judging bias) grading 3 explicit binary criteria (`identifies_failing_component`, `identifies_trigger`, `explains_causal_chain`) and persists `judge_reasoning` for error analysis.
- **Remediation & CLI hallucination checks:** Scores `expected_immediate_action`, flags CLI commands not grounded in retrieved runbooks (`hallucinated_command_rate`), computes `escalation_f1`, and enforces `prompt_injection_pass_rate == 100%`.
- **Reproducible CLI & CI:** `python scripts/run_evals.py --ablation --mode full` runs v1 (No-RAG), v2 (Dense), and v3 (Hybrid RRF + Reranker) back-to-back and writes timestamped JSON + Markdown scorecards with an error-analysis section to `backend/evals/results/`.

---

## 6. Multi-Provider LLM & Embedding Abstraction (NVIDIA NIM + Gemini)

**Decision:** Decouple RCA reasoning and LLM-as-a-Judge evaluation behind a provider-agnostic `LLMFactory` (`backend/app/llm/`), supporting both **NVIDIA NIM** (OpenAI-compatible `https://integrate.api.nvidia.com/v1`) and **Google Gemini** via `LLM_PROVIDER=nvidia|gemini`, plus pluggable `EMBEDDING_PROVIDER=gemini|nvidia`.

**Why this matters in production:**
- **Zero vendor lock-in & quota resilience:** Swapping from Gemini to NVIDIA NIM (`mistralai/mistral-large-2-instruct` investigator + distinct `meta/llama-3.3-70b-instruct` judge) requires only changing `backend/.env` — zero code changes in the RAG pipeline or evaluation harness.
- **Hardened OpenAI-compatible structured outputs (`nvidia_nim_provider.py`):** Includes streaming with live repetition-loop detection, thread-safe adaptive 400 fallbacks (`chat_template_kwargs`, `stream_options`, `response_format`, `max_tokens`), `<think>` / markdown-fence stripping, schema-envelope unwrapping, exponential backoff on 429/5xx, and 1 corrective retry on Pydantic validation errors.
- **Zero-migration mixed mode:** Teams can run NVIDIA NIM for high-volume RCA + eval judge calls while keeping existing 768-dim Gemini embeddings in `pgvector` (`EMBEDDING_PROVIDER=gemini`), or migrate fully to NVIDIA NIM embeddings (`EMBEDDING_PROVIDER=nvidia`, `EMBEDDING_DIMENSIONS=1024`) with automatic table recreation via `python -m app.data.seed_runbooks --reseed`.

---

## Related

- [`backend/evals/README.md`](../backend/evals/README.md) — evaluation slices and CLI usage.
- [`scripts/run_evals.py`](../scripts/run_evals.py) — offline benchmark and 3-way ablation runner.
- [`UAT_SANITY_SIGN_OFF.md`](../UAT_SANITY_SIGN_OFF.md) — initial v0.2 pre-deployment UAT record.
