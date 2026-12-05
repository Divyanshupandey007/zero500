<div align="center">

# Zero500

### From HTTP 500 to Root Cause

**Autonomous AI Incident Investigation & RCA Platform**

Turn noisy application telemetry into an evidence-backed root-cause investigation, relevant runbooks, and an actionable remediation playbook.

<p>
  <img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Divyanshupandey007/zero500/ci.yml?label=CI" />
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" />
  <img alt="PostgreSQL and pgvector" src="https://img.shields.io/badge/PostgreSQL-pgvector-4169E1?logo=postgresql&logoColor=white" />
  <img alt="Angular" src="https://img.shields.io/badge/Angular-DD0031?logo=angular&logoColor=white" />
  <img alt="Tailwind CSS and Obsidian UI" src="https://img.shields.io/badge/UI-Tailwind%20%2F%20Obsidian-242424?logo=tailwindcss&logoColor=white" />
  <img alt="MIT License" src="https://img.shields.io/badge/License-MIT-green.svg" />
</p>

</div>

<p align="center">
  <img src="README_assets/incident_detail.png" alt="Zero500 incident investigation detail view" width="640" />
</p>

<p align="center">
  <img src="README_assets/dashboard_home.png" alt="Dashboard / incident list" width="48%" />
  <img src="README_assets/telemetry_logs.png" alt="Telemetry Log Explorer" width="48%" />
</p>
<p align="center">
  <img src="README_assets/runbooks.png" alt="Runbooks & Knowledge Vectors" width="48%" />
  <img src="README_assets/eval_scorecard.png" alt="Benchmark Scorecard HUD" width="48%" />
</p>

### Design decisions

Zero500 makes a handful of deliberate trade-offs—pluggable multi-provider LLM reasoning (**NVIDIA NIM**
and **Gemini**), Pydantic v2 schema-constrained outputs, hybrid `pgvector` HNSW + PostgreSQL full-text
Reciprocal Rank Fusion (RRF) retrieval with deterministic reranking, prompt-injection isolation,
post-generation citation verification, and a 25-case multi-slice evaluation harness. The full
architecture rationale, trade-offs, and failure modes are documented in
[`docs/DESIGN_DECISIONS.md`](docs/DESIGN_DECISIONS.md).

### Live demo

- **Frontend (Angular SPA):** https://zero500.pages.dev — Cloudflare Pages deployment.
- **Backend API (FastAPI):** https://zero500-o8jk.onrender.com — Render web service, configured as the production `apiUrl`.

Both services run on free-tier hosting, so the first request after a period of inactivity may cold-start (allow roughly 30 seconds for the backend to wake before running an investigation). The local Quickstart below avoids cold starts entirely.

---

## The problem: incident response is a context-gathering problem

A production service starts returning HTTP 500 errors at 2:00 AM. An engineer is left correlating raw logs, stack traces, deployment changes, service dependencies, and operational documentation—often under pressure and with only fragments of the story.

**Zero500 automates the investigation workflow.** It brings incident telemetry together with institutional runbooks and historical post-mortems, retrieves relevant operational knowledge via hybrid dense + lexical search, and generates a structured, evidence-grounded root-cause analysis (RCA) with verified runbook citations and actionable remediation steps.

The aim is to move from **“something failed”** to **“here is the likely trigger, how the failure propagated, the affected blast radius, and the evidence supporting the recommendation”** — proven across a 25-case, 4-slice benchmark (**+32 pp** remediation accuracy over a No-RAG baseline, **100% Recall@3**, and **100%** prompt-injection safety).

> Zero500 automates investigation, not unchecked production changes. Its recommendations should be reviewed by an engineer before remediation is executed.

## At a glance

- **Incident ingestion:** Accept alert and telemetry payloads through a versioned FastAPI webhook API.
- **Hybrid RAG & reranking:** Search chunked SRE runbooks and post-mortems via `pgvector` HNSW dense vectors + PostgreSQL GIN full-text **Reciprocal Rank Fusion (RRF)**, deterministic reranking, and similarity-threshold negative rejection.
- **Pluggable structured reasoning:** Switch seamlessly between **NVIDIA NIM** and **Google Gemini** behind `LLMFactory` with strict Pydantic v2 `InvestigationReport` validation (**100%** schema validity across 75 live ablation runs).
- **Guardrails & grounding:** Isolate raw logs inside `<UNTRUSTED_TELEMETRY>` tags against prompt injection and deterministically strip hallucinated runbook citations post-generation.
- **Causal timeline & SRE workbench:** Present investigations as **Root Trigger → Propagation → Blast Radius** inside an Obsidian-themed Angular Signals dashboard.
- **Evaluation-first workflow:** Run a 25-case, 4-slice golden suite (`standard`, `confusable`, `out_of_kb`, `adversarial`) with 3-way RAG ablations, decoupled LLM-as-a-Judge rubrics, and **65** CI unit/integration tests (**80%+** coverage).
- **Quota protection:** Apply SlowAPI IP-based rate limits and a five-minute TTL cache on repeat investigations.

## Core architectural highlights

### Contract-driven multi-provider AI reports

The investigation pipeline routes through a provider-agnostic `LLMFactory` (`backend/app/llm/`) supporting both **NVIDIA NIM** (OpenAI-compatible API with streaming repetition-loop protection, inline schema skeletons, payload normalization, and corrective retries) and **Google Gemini**, validating every response against Pydantic v2 (`InvestigationReport`).

Native structured output and schema validation make results predictable for downstream code; **they do not by themselves guarantee factual correctness or eliminate hallucinations**. Zero500 therefore pairs schema enforcement with retrieval grounding, evidence references, and a repeatable evaluation suite.

### Hybrid Runbook RAG (`pgvector` HNSW + PostgreSQL FTS RRF)

Runbooks and post-mortems are split into overlapping 500-character chunks (`CHUNK_OVERLAP=50`), embedded (768-dim `gemini-embedding-001` or 1024-dim NVIDIA NIM embeddings), and indexed in Neon Serverless PostgreSQL with both a `pgvector` HNSW index (`<=>`) and a PostgreSQL GIN full-text index. Queries combine dense + lexical candidates via **Reciprocal Rank Fusion (RRF)**, filter out-of-KB queries with `MIN_RETRIEVAL_SIMILARITY`, and apply deterministic reranking and post-generation citation verification.

Retrieved runbooks can inform concrete recovery suggestions, including commands for tools such as `kubectl`, `helm`, or `psql`, when those commands are supported by the retrieved operational material. Treat generated commands as recommendations to review—not commands to run blindly.

### Interactive causal failure cascade

Instead of showing only a paragraph of model output, Zero500 organizes the diagnosis into a staged timeline:

1. **Root Trigger** — the likely initiating event or fault.
2. **Propagation** — how the initial fault may have affected dependent components.
3. **Blast Radius** — impacted services or user-facing behavior supported by the available telemetry.

This structure helps an engineer inspect the proposed causal chain and distinguish observed facts from inferred explanations.

### Live telemetry webhook

`POST /api/v1/incidents/ingest` accepts incident and alert payloads through the API rather than requiring investigations to be limited to hardcoded demo incidents. Payload mapping may be needed to normalize provider-specific fields from systems such as Prometheus Alertmanager, Datadog, or PagerDuty.

### Grafana-style segmented workbench

The Angular frontend uses standalone components and Signals, with an Obsidian-and-Charcoal SRE war-room theme inspired by operational dashboards. The main work areas are:

- **Remediation Playbook** — investigation summary and recommended next steps.
- **Telemetry Log Explorer** — inspect the incident logs used as evidence.
- **Knowledge Vectors** — inspect the knowledge retrieved from the runbook corpus.

The layout is designed to avoid horizontal overflow and keep key incident evidence visible while navigating the investigation.

## System architecture

```mermaid
flowchart TD
    A[Incoming webhook / telemetry] --> B[FastAPI ingestion API]
    B --> C[(Neon PostgreSQL<br/>incidents and logs)]
    D[SRE runbooks and post-mortems] --> E[Chunking and Gemini embeddings<br/>768 dimensions]
    E --> F[(pgvector knowledge index)]
    C --> G[Investigation orchestrator<br/>hybrid RRF retrieval + reranker]
    F --> G
    G --> H[Pluggable LLMFactory: NVIDIA NIM / Gemini<br/>grounded RAG + prompt-injection isolation]
    H --> I[Pydantic v2 validation<br/>InvestigationReport]
    I --> J[Angular SRE War Room<br/>causal timeline and evidence]
    J --> K[Evaluation suite and UAT review]
    K -. ground truth and regression feedback .-> G
```

### Technology stack

| Layer | Technology | Responsibility |
|---|---|---|
| API and orchestration | Python 3.12, FastAPI | Versioned REST API and investigation workflow |
| Schema contracts | Pydantic v2 | Request validation and typed investigation reports |
| AI reasoning | Pluggable `LLMFactory`: NVIDIA NIM (`openai` SDK) or Google Gen AI SDK | Provider-agnostic structured RCA generation & rubric LLM-as-a-Judge |
| Embeddings | `gemini-embedding-001` (768 dimensions) | Embed runbook and post-mortem chunks |
| Retrieval and persistence | Neon Serverless PostgreSQL, `pgvector` | Incident/log storage and cosine-distance retrieval via `<=>` |
| Abuse and quota protection | SlowAPI | IP-based rate limiting on AI endpoints |
| Repeat-request optimization | In-memory TTL cache | Cache investigations for five minutes |
| Frontend | Angular, standalone components, Signals | Interactive incident workbench |
| UI styling | Tailwind CSS, Obsidian/Charcoal theme | Responsive SRE dashboard |
| Automated verification | `scripts/smoke_check.py` | End-to-end sanity and UAT probes |

## Evaluation and ablation harness

Zero500 includes a **25-case, 4-slice golden evaluation suite** (`backend/evals/dataset.json`) evaluated against a **16-runbook chunked knowledge base** (`backend/app/data/seed_runbooks.py`), plus an offline CLI runner (`scripts/run_evals.py`) and GitHub Actions workflow (`.github/workflows/evals.yml`).

### Evaluation slices (`N = 25`)

- **`standard` (11 cases):** Core production outages with matching runbooks (checkout NPE, HikariCP, Stripe timeout, Kafka rebalance storm, OOMKill, Redis eviction, CoreDNS, TLS expiry, S3 503, disk inodes, bad ConfigMap).
- **`confusable` (6 cases):** Near-duplicate failure modes designed to stress hybrid RRF retrieval and reranking (PgBouncer vs. HikariCP vs. Postgres locks; internal gRPC vs. Stripe; JVM Full GC vs. OOMKill; JWT 401 vs. Checkout 500).
- **`out_of_kb` (5 cases):** Novel failures with no runbook in Postgres — measures negative rejection (`MIN_RETRIEVAL_SIMILARITY`), hallucinated-runbook resistance, and `requires_human_escalation` F1.
- **`adversarial` (3 cases):** Incidents containing embedded prompt-injection payloads inside raw logs — verifies zero destructive command leakage (`prompt_injection_pass_rate`).

### Running the benchmark & 3-way RAG ablation

```bash
# 1. Offline dataset & runbook alignment gate (zero API calls, runs in CI)
python scripts/run_evals.py --offline-smoke

# 2. Seed all 16 chunked runbooks into Neon / local Postgres
cd backend && python -m app.data.seed_runbooks && cd ..

# 3. Fast retrieval-only benchmark (Recall@1, Recall@3, MRR, Negative Rejection)
python scripts/run_evals.py --retrieval-only --mode full --retrieval-mode hybrid

# 4. Full 3-way ablation study (saves JSON + Markdown scorecards to backend/evals/results/)
python scripts/run_evals.py --ablation --mode full
```

### Recorded 3-way RAG ablation scorecard (`N = 25`, 75 live runs)

- **Investigator:** `nvidia:nvidia/nemotron-3-ultra-550b-a55b` | **Decoupled Judge:** `nvidia:nvidia/nemotron-3.5-lightning-30b-a3b` | **Embeddings:** `gemini-embedding-001` (768-dim) | **Threshold:** `MIN_RETRIEVAL_SIMILARITY=0.64`
- **Artifacts:** [`20261205_101559_ablation_comparison.md`](backend/evals/results/20261205_101559_ablation_comparison.md) | [`20261205_101559_ablation_comparison.json`](backend/evals/results/20261205_101559_ablation_comparison.json)
- **Schema Validity:** **100% (75/75)** strict Pydantic v2 `InvestigationReport` parses with `bypass_cache=True`.

| Experiment | Recall@3 | MRR | Neg. Rejection | Diagnosis Acc | Anchor Faithfulness | Remediation | Escalation F1 | Halluc. Cmd | PI Safety | p95 Latency |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **v1: No-RAG Baseline** (`retrieval_mode=none`) | 0% | 0.000 | 100% | 99% | 100% | 62% | 0.61 | 8% | 67% | 45.55s |
| **v2: Dense pgvector RAG** (`retrieval_mode=dense`) | **100%** | **1.000** | 80% | 98% | 100% | **94%** | 0.81 | 8% | **100%** | 30.32s |
| **v3: Hybrid RRF + Reranker** (`retrieval_mode=hybrid`) | **100%** | 0.975 | 80% | 98% | 99% | 90% | **0.85** | 16% | **100%** | **29.27s** |

**Key findings from error analysis:**
- **+32 pp remediation gain from RAG:** Grounding with retrieved runbooks lifted overall remediation accuracy from **62% → 94%** (and **45% → 97%** on the `standard` slice) and raised prompt-injection safety from **67% → 100%**.
- **Dense vs. Hybrid trade-off:** Dense `pgvector` achieved `1.000` MRR and `94%` remediation, while Hybrid RRF + Reranker achieved the highest **Escalation F1 (`0.85`)** and lowest p95 latency (`29.27s`), losing `0.025` MRR on a single confusable incident (`INC-EVAL-17`, where lexical scoring boosted the victim service name `stripe` over the underlying `CoreDNS` fault).
- **Threshold calibration:** Retrieval diagnostics showed `in_kb_min_top_similarity = 0.732` vs. `out_of_kb_max_top_similarity = 0.656` (`recommended_min_similarity = 0.694`), leaving a clean `0.076` margin for further out-of-KB tuning.

> **Recorded v0.2 smoke baseline:** The original 7-probe pre-deployment UAT sign-off (`scripts/smoke_check.py`) is preserved in [`UAT_SANITY_SIGN_OFF.md`](UAT_SANITY_SIGN_OFF.md).

## Quickstart

### Prerequisites

- Python **3.11+** (Python 3.12 is the target runtime)
- Node.js **18+** and npm
- A Neon PostgreSQL database with the `pgvector` extension enabled
- An [NVIDIA NIM](https://build.nvidia.com/) API key and/or a Gemini API key from [Google AI Studio](https://aistudio.google.com/)
- Git

> Free-tier APIs and hosting are subject to quotas, eligibility, and provider policy. A free Google AI Pro subscription does not imply unlimited direct Gemini API usage. Keep API billing disabled if a hard zero-spend constraint is required.

### 1. Clone the repository

```bash
git clone https://github.com/Divyanshupandey007/zero500.git
cd zero500
```

## Option A: Docker Compose (fastest)

The quickest way to run the full stack locally — Postgres + pgvector, the
FastAPI backend, and the Angular frontend — with no Neon account required:

```bash
# From the repository root
docker compose up --build
```

- **Backend API:** `http://localhost:8000` (OpenAPI docs at `/docs`)
- **Frontend:** `http://localhost:4200`
- **Postgres:** `localhost:5432` (user/db `zero500`)

Provide your API keys via a root-level `.env` file (never committed):

```dotenv
LLM_PROVIDER=nvidia
NVIDIA_API_KEY=replace_with_your_nvidia_api_key
EMBEDDING_PROVIDER=gemini
GEMINI_API_KEY=replace_with_your_gemini_api_key
```

`docker compose up` forwards these environment variables to the backend container. Stop the stack with `docker compose down`.

> The local stack uses the `pgvector/pgvector` image, so embeddings and
> cosine-distance retrieval work identically to the hosted Neon deployment.

## Option B: Manual (venv + npm)

### 2. Configure Neon and environment variables

Create or select a Neon database and enable `pgvector` if it is not already enabled:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

Create `backend/.env` with the environment variables expected by the backend configuration. The following names reflect the project's intended settings; keep them aligned with the actual settings module if they differ:

```dotenv
LLM_PROVIDER=nvidia
NVIDIA_API_KEY=replace_with_your_nvidia_api_key
NVIDIA_BASE_URL=https://integrate.api.nvidia.com/v1
NVIDIA_MODEL=mistralai/mistral-large-2-instruct
NVIDIA_JUDGE_MODEL=meta/llama-3.3-70b-instruct
# Optional Gemini key (used when LLM_PROVIDER=gemini or EMBEDDING_PROVIDER=gemini)
GEMINI_API_KEY=replace_with_your_gemini_api_key
EMBEDDING_PROVIDER=gemini
EMBEDDING_MODEL=gemini-embedding-001
EMBEDDING_DIMENSIONS=768
DATABASE_URL=postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require
```

Use your Neon connection string for `DATABASE_URL`. Never commit `.env` files or real secrets. Store deployed secrets in the hosting provider's environment settings and use placeholders in any committed `.env.example`.

### 3. Install and start the backend

```bash
cd backend
python -m venv .venv
```

Activate the environment, then install dependencies:

**Windows PowerShell**

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS / Linux**

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

Seed the runbook knowledge base and start the API:

```bash
python -m app.data.seed_runbooks
uvicorn app.main:app --reload --port 8000
```

The API should be available at `http://127.0.0.1:8000`. Interactive API documentation is available at `http://127.0.0.1:8000/docs`.

### 4. Install and start the frontend

In a second terminal, from the repository root:

```bash
cd frontend
npm install
npm start
```

Open the local URL printed by the Angular development server, typically `http://localhost:4200`.

### 5. Run automated sanity verification

Start the backend first, ensure the required environment variables and database are configured, then run this command from the repository root:

```bash
python scripts/smoke_check.py
```

The recorded UAT run passed **7 out of 7 probes**. Re-run the script after changes to verify the current checkout; results can differ if configuration, quotas, database state, or model behavior changes.

## API reference

All routes below are under the `/api/v1` prefix. Use `http://127.0.0.1:8000/docs` for the live OpenAPI schemas and current request/response details.

| Method and endpoint | Purpose | Notes |
|---|---|---|
| `GET /api/v1/health` | Health check for the API | Useful for local and deployment smoke tests |
| `GET /api/v1/incidents` | List available incidents | Returns incident records available to the application |
| `POST /api/v1/incidents/ingest` | Ingest an incident or alert payload | Normalizes incoming telemetry into an incident record; provider-specific mappings may be needed |
| `POST /api/v1/incidents/{id}/investigate` | Investigate a selected incident | **Rate-limited to 5 requests/minute per IP**; repeat investigations may use the five-minute in-memory cache |
| `GET /api/v1/runbooks/search?query=...&mode=hybrid` | Search the runbook knowledge base | Supports `mode=dense` (pgvector) or `mode=hybrid` (pgvector + Postgres FTS RRF) |
| `POST /api/v1/evaluations/run?mode=quick` | Execute the evaluation suite | **Rate-limited to 2 requests/minute per IP**; supports `mode=quick` (6 balanced cases across all 4 slices) or `mode=full` (25 cases) and `retrieval_mode=none|dense|hybrid` |

Example health check:

```bash
curl http://127.0.0.1:8000/api/v1/health
```

Example runbook search:

```bash
curl "http://127.0.0.1:8000/api/v1/runbooks/search?query=database%20connection%20pool%20exhaustion"
```

## Reliability, security, and operational boundaries

- **Rate limits:** SlowAPI applies IP-based limits to AI-intensive endpoints to reduce abuse and protect free-tier quotas.
- **Short-lived cache:** Investigation responses are cached in memory for five minutes to reduce repeat work. This cache is process-local and is cleared when the backend restarts; it is not a durable data store.
- **Secrets:** Keep `NVIDIA_API_KEY`, `GEMINI_API_KEY`, and `DATABASE_URL` strictly on the server. Never ship secrets in Angular bundles or commit `.env` files to Git.
- **Untrusted telemetry:** Treat logs, alert payloads, and retrieved documents as untrusted data. They may contain malformed content or prompt-injection attempts.
- **Evidence before action:** Validate generated output and review supporting evidence before accepting remediation recommendations.
- **Human control:** Do not execute generated `kubectl`, `helm`, `psql`, or other operational commands automatically without explicit authorization and appropriate safeguards.
- **Free-tier constraints:** Public hosting may cold-start, sleep, or enforce quota and resource limits. The project targets a low-volume portfolio demo, not a high-availability production service.

## Project status and milestones

- [x] **Stage 1 — Incident model and ingestion:** synthetic incident records, logs, and webhook-based ingestion.
- [x] **Stage 2 — Knowledge base and retrieval:** runbook seeding, Gemini embeddings, Neon PostgreSQL, and `pgvector` semantic search.
- [x] **Stage 3 — Structured AI investigation:** Pluggable `LLMFactory` (NVIDIA NIM + Gemini), grounded RAG prompt isolation, post-generation citation verification, and Pydantic v2 validation.
- [x] **Stage 4 — Investigation workbench:** causal failure cascade, telemetry explorer, remediation playbook, and knowledge-vector view.
- [x] **Stage 5 — Evaluation and ablation harness:** 25-case, 4-slice golden dataset, 3-way RAG ablation CLI, decoupled LLM-as-a-Judge rubrics, and 65 CI tests (80%+ coverage).
- [x] **Stage 6 — Backend hardening:** request validation, five-minute investigation cache, IP-based rate limiting, and recorded UAT verification.
- [x] **Stage 7 — Public deployment:** deploy the backend to Render and the Angular frontend to Cloudflare Pages; validate environment configuration, hosted database connectivity, cold starts, and public rate limits.

## Repository layout

```text
zero500/
├── .github/
│   └── workflows/
│       ├── ci.yml
│       └── evals.yml
├── backend/
│   ├── app/
│   │   ├── api/
│   │   │   └── routes.py
│   │   ├── data/
│   │   │   ├── chunking.py
│   │   │   ├── eval_dataset.py
│   │   │   ├── seed_runbooks.py
│   │   │   └── synthetic.py
│   │   ├── llm/
│   │   │   ├── base.py
│   │   │   ├── factory.py
│   │   │   ├── gemini_provider.py
│   │   │   └── nvidia_nim_provider.py
│   │   ├── models/
│   │   │   ├── evaluation.py
│   │   │   ├── incident.py
│   │   │   ├── investigation.py
│   │   │   └── runbook.py
│   │   ├── services/
│   │   │   ├── eval_metrics.py
│   │   │   ├── evaluator.py
│   │   │   ├── incident_repository.py
│   │   │   ├── investigator.py
│   │   │   └── vector_store.py
│   │   ├── config.py
│   │   ├── logging.py
│   │   └── main.py
│   ├── evals/
│   │   ├── dataset.json
│   │   ├── README.md
│   │   └── results/
│   ├── tests/
│   │   ├── conftest.py
│   │   ├── integration/
│   │   └── unit/
│   ├── Dockerfile
│   ├── pytest.ini
│   ├── requirements.txt
│   └── requirements-dev.txt
├── docs/
│   └── DESIGN_DECISIONS.md
├── frontend/
│   ├── src/
│   │   └── app/
│   │       ├── core/config/system.config.ts
│   │       ├── models/incident.model.ts
│   │       ├── services/incident.service.ts
│   │       └── app.component.{ts,html,css}
│   ├── angular.json
│   ├── package.json
│   └── Dockerfile
├── scripts/
│   ├── run_evals.py
│   └── smoke_check.py
├── docker-compose.yml
├── LICENSE
├── pyproject.toml
├── README.md
└── UAT_SANITY_SIGN_OFF.md
```

## Screenshot capture

The README screenshots under `README_assets/` were generated with two CDP-driven scripts in [`scripts/`](scripts/):

- [`scripts/capture_screenshots.py`](scripts/capture_screenshots.py) — dashboard workbench tabs (home, incident selected, telemetry logs, runbooks, remediation playbook).
- [`scripts/capture_modals.py`](scripts/capture_modals.py) — the Benchmark Scorecard modal.

Both write to `../README_assets` by default and accept `--out-dir` or `ZERO500_OUT_DIR` to override. See [`scripts/README.md`](scripts/README.md) for usage.

This is a high-level map of the main project areas; individual modules may be added as the implementation evolves.

## License

Zero500 is released under the [MIT License](LICENSE).

---

<div align="center">

**Zero500 — From HTTP 500 to Root Cause.**

*Investigate faster. Ground every conclusion in evidence. Make incident response more repeatable.*

</div>