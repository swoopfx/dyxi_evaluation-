# dyxi_ingest — Child Gameplay Assessment & Ingestion Service

`dyxi_ingest` is a **FastAPI + LiteLLM + Docling + Google Cloud Storage + PostgreSQL / MySQL (SQLAlchemy)** backend service that evaluates child gameplay sessions against game-specific educational documentation and metric rubrics, stores normalized evaluation records atomically across 11 relational tables, and serves active evaluation history over secured REST endpoints.

---

## 1. Architecture & Data Flow

```mermaid
flowchart LR
    Client["Client / Game Backend"] -->|POST /evaluate + X-API-Key| API["FastAPI (src/web/main.py)"]
    API -->|1. Auth, Rate-Limit, Depth/Size| Sec["Security Layer (src/web/security.py)"]
    API -->|2. Recursive Docling Read\n<game_name>/information/**\n<game_name>/evaluation/**| GCS["Google Cloud Storage\n(Full-Document Markdown)"]
    GCS -->|3. Merged Folder Docs +\nHTTP game_payload| Prompts["Prompt Templates\n(src/dyxi_ingest/prompts.py)"]
    Prompts -->|4. Static System + 6-Var User Prompt| Router["LiteLLM Router\nPrimary: gemini-3.5-flash-lite\nFallbacks (least-busy): gpt-6-luna, deepseek-v4-flash"]
    Router -->|5. Validated 4-Key JSON\nACID Transaction| DB["PostgreSQL or MySQL\n(11 Normalized Tables)"]
    Client -->|GET /read/user_id\nGET /read/user_id/game_id| API
    API -->|Parameterized SQL Joins\nWHERE is_deprecated = FALSE| DB
    Client -->|PATCH /deprecate/user_id| API
    API -->|Atomic UPDATE\nis_deprecated = TRUE| DB
```

### How an Evaluation Works
1. Client sends `POST /evaluate` with `user_id`, `game_name`, optional `game_id`, and `game_payload`.
2. FastAPI authenticates `X-API-Key`, enforces sliding-window rate limits, and validates payload size and nesting depth.
3. `read_gcs_folder_recursive(game_name)` reads all supported documents recursively via **Docling** (zero chunking, `TableFormerMode.ACCURATE` + `do_formula_enrichment=True` for unbroken tables and LaTeX formulas):
   - All files under `<game_name>/information/**` are merged into one Markdown document → `game_info`.
   - All files under `<game_name>/evaluation/**` are merged into one Markdown document → `game_metric_evaluation`.
   - The HTTP `game_payload` is fed directly (XML-fenced) → `child_gameplay_metric`.
4. `acall_llm` calls `gemini/gemini-3.5-flash-lite` as primary with `openai/gpt-6-luna` + `deepseek/deepseek-v4-flash` as a `least-busy` fallback pool.
5. The validated 4-key JSON (`user_challenge`, `evaluation`, `resolution`, `reason`) is persisted atomically across **11 normalized PostgreSQL or MySQL tables** with `user_id`, `game_id`, `created_at` (UTC), and `is_deprecated = FALSE`.

---

## 2. Project Structure

```text
dyxi_ingest/
├── config.py                       # .env-first -> Cloud Run env + Secret Manager config
├── .env / .env.example             # Local env & configuration template
├── Dockerfile                      # Production Cloud Run container (Uvicorn PID 1)
├── cloudbuild.yaml                 # Build -> One-time Bootstrap Job -> Cloud Run Service
├── pyproject.toml / uv.lock        # Python 3.15.3 + uv locked dependencies
├── requirements.txt                # Exported pinned dependency list
├── docs/
│   ├── DEPLOYMENT.md               # End-to-end Google Cloud Run + Cloud SQL runbook
│   ├── EVALUATION_OUTPUT_SPEC.md   # Complete JSON evaluation output key-by-key spec
│   └── database_erd.md             # Relational ERD (11 PostgreSQL/MySQL tables)
├── sql/
│   ├── postgresql_create_tables.sql # Native PostgreSQL DDL (enforced PK/FK + indexes)
│   └── mysql_create_tables.sql      # Native MySQL 8+ InnoDB DDL (enforced PK/FK + indexes)
├── scripts/
│   ├── create_db_tables.py         # CLI to preview or apply PostgreSQL/MySQL schema
│   ├── prod_bootstrap.py           # One-time deployment check/provision script
│   ├── deploy_cloud_run.ps1        # Turnkey Cloud Build deployment script
│   └── sync_env_to_cloud_run.ps1   # Syncs .env secrets & config to Secret Manager + Cloud Run
└── src/
    ├── dyxi_ingest/
    │   ├── database_store.py       # SQLAlchemy Core store (PostgreSQL pg8000 & MySQL pymysql)
    │   ├── gcs_reader.py           # Docling full-doc GCS reader & information/evaluation merger
    │   ├── llm.py                  # LiteLLM Router (primary + least-busy fallbacks)
    │   └── prompts.py              # Static SYSTEM_PROMPT & 6-section USER_PROMPT_TEMPLATE
    └── web/
        ├── main.py                 # FastAPI app (/evaluate, /read, /deprecate, /docs)
        ├── security.py             # X-API-Key, rate limiting, payload guards, JSON validation
        ├── logging_config.py       # Cloud Logging JSON + X-Cloud-Trace-Context correlation
        └── routers/health.py       # GET /health (liveness) & GET /ready (readiness)
```

---

## 3. Quick Start & Common Commands

```powershell
# 1. Install dependencies
uv sync

# 2. Preview or create PostgreSQL / MySQL tables
uv run python scripts/create_db_tables.py --dry-run --dialect postgresql
uv run python scripts/create_db_tables.py --dry-run --dialect mysql
uv run python scripts/create_db_tables.py

# 3. Run one-time production readiness check (DB schema + LLM keys)
uv run python scripts/prod_bootstrap.py

# 4. Run FastAPI locally (Swagger UI at http://127.0.0.1:8000/docs)
uv run fastapi dev src/web/main.py

# 5. Sync .env secrets/config to Secret Manager & Cloud Run, then deploy
.\scripts\sync_env_to_cloud_run.ps1 -DryRun
.\scripts\deploy_cloud_run.ps1 -DryRun
```

---

## 4. Documentation Index
- **Evaluation JSON Output Spec**: [docs/EVALUATION_OUTPUT_SPEC.md](docs/EVALUATION_OUTPUT_SPEC.md)
- **Database Schema & ERD**: [docs/database_erd.md](docs/database_erd.md) | [sql/postgresql_create_tables.sql](sql/postgresql_create_tables.sql) | [sql/mysql_create_tables.sql](sql/mysql_create_tables.sql)
- **Google Cloud Run Deployment Guide**: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
