# dyxi_ingest — Production Deployment Guide (Google Cloud Run + PostgreSQL / MySQL)

This is the architecture-aligned production deployment runbook for **`dyxi_ingest`** on **Google Cloud Run** backed by **PostgreSQL** or **MySQL** (via SQLAlchemy 2.x with pure-Python `pg8000` / `pymysql` drivers):

- **Cloud Build** ([cloudbuild.yaml](../cloudbuild.yaml)) + **PowerShell Deploy Wrapper** ([scripts/deploy_cloud_run.ps1](../scripts/deploy_cloud_run.ps1))
- **Env & Secret Sync Script** ([scripts/sync_env_to_cloud_run.ps1](../scripts/sync_env_to_cloud_run.ps1))
- **PostgreSQL or MySQL Database**: Supports **both** Google Cloud SQL Unix sockets (`--set-cloudsql-instances` → `/cloudsql/<project>:<region>:<instance>`) AND external managed TCP `DATABASE_URL` (Supabase, Neon, Cloud SQL Public/Private IP, RDS, self-hosted)
- **Google Cloud Secret Manager** for LLM keys (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`), `API_KEY`, and database credentials (`DATABASE_URL` or `DB_PASSWORD`)
- **One-Time Cloud Run Bootstrap Job** (`dyxi-ingest-bootstrap` running [scripts/prod_bootstrap.py](../scripts/prod_bootstrap.py)) executed **once per deployment** to verify/create all 11 relational tables and validate LLM keys
- **Autoscaling Cloud Run Service** (`dyxi-ingest` running Uvicorn + FastAPI with self-hosted Swagger UI)

---

## 1. End-to-End Architecture

```mermaid
flowchart TB
    subgraph Deploy["1. Deployment Pipeline — Runs ONCE Per Release"]
        Dev["scripts/deploy_cloud_run.ps1\nor Git Trigger"] --> CB["Google Cloud Build\n(cloudbuild.yaml)"]
        CB -->|"Build & Push\n:${BUILD_ID} + :latest"| AR["Artifact Registry\n(dyxi-ingest)"]
        CB -->|"Execute ONCE\n--tasks 1 --max-retries 0 --wait"| Job["Cloud Run Job\ndyxi-ingest-bootstrap\n(scripts/prod_bootstrap.py)"]
        Job -->|"Verify/Create 11 Tables\n& is_deprecated"| DB
        Job -->|"Verify GEMINI, OPENAI,\nDEEPSEEK Keys"| SM
        CB -->|"Deploy ONLY if\nBootstrap Exits 0"| CR
    end

    subgraph Runtime["2. Autoscaling Runtime"]
        Caller["Game Backend / Client"] -->|"HTTPS + X-API-Key"| CR["Cloud Run Service\ndyxi-ingest\n(Uvicorn + FastAPI)"]
        CR -->|"POST /evaluate:\n<game_name>/information/** -> game_info\n<game_name>/evaluation/** -> game_metric_evaluation"| GCS["Google Cloud Storage\n(Docling Full-Doc Markdown)"]
        CR -->|"Static SYSTEM_PROMPT +\n6-Section USER_PROMPT_TEMPLATE"| Router["LiteLLM Router"]
        Router -->|"Primary"| Gemini["Gemini\ngemini-3.5-flash-lite"]
        Router -.->|"Fallback (least-busy)"| GPT["OpenAI\ngpt-6-luna"]
        Router -.->|"Fallback (least-busy)"| DeepSeek["DeepSeek\ndeepseek-v4-flash"]
        CR -->|"ACID 11-Table Insert\nGET /read (is_deprecated=FALSE)\nPATCH /deprecate/{user_id}"| DB["PostgreSQL or MySQL\n(Cloud SQL Socket or TCP)"]
    end

    subgraph IdentityObs["3. Identity, Secrets & Observability"]
        SA["Cloud Run Runtime SA\ndyxi-ingest-sa\n(ADC — Zero Key Files)"] -.->|"Built-in Identity"| Job
        SA -.->|"Built-in Identity"| CR
        SM["Google Secret Manager\n(LLM Keys, API_KEY, DB Secret)"] -.->|"Env / Runtime Fallback"| Job
        SM -.->|"Env / Runtime Fallback"| CR
        CR -->|"Cloud Logging JSON +\nX-Cloud-Trace-Context"| Obs["Cloud Logging &\nCloud Error Reporting"]
    end
```

---

## 2. GCP Project & API Enablement

```bash
export PROJECT_ID="dyxi-502320"
export REGION="europe-west4"
export GCS_BUCKET_NAME="dyxi_502320_game_evaluation"
export AR_REPO="dyxi-ingest"
export SERVICE_NAME="dyxi-ingest"
export BOOTSTRAP_JOB_NAME="dyxi-ingest-bootstrap"
export RUNTIME_SA_NAME="dyxi-ingest-sa"
export RUNTIME_SA="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud config set project "${PROJECT_ID}"
gcloud config set builds/polling_interval 10

gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  sqladmin.googleapis.com \
  storage.googleapis.com \
  secretmanager.googleapis.com \
  logging.googleapis.com \
  clouderrorreporting.googleapis.com
```

---

## 3. Service Account & Least-Privilege IAM (Zero Static Key Files)

| IAM Role | Scope | Why It Is Needed |
| --- | --- | --- |
| `roles/cloudsql.client` | Project | Connects Cloud Run to Cloud SQL via `/cloudsql/<project>:<region>:<instance>` Unix socket |
| `roles/storage.objectViewer` | GCS Bucket | Recursive read-only access to `<game_name>/information/` and `<game_name>/evaluation/` |
| `roles/secretmanager.secretAccessor` | Per Secret | Access to LLM keys, `API_KEY`, and `DATABASE_URL` / `DB_PASSWORD` |

```bash
gcloud iam service-accounts create "${RUNTIME_SA_NAME}" \
  --display-name="dyxi-ingest Cloud Run Runtime SA"

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/cloudsql.client"

gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET_NAME}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/storage.objectViewer"
```

---

## 4. GCS Bucket Folder Layout

Organize game documentation into folders matching each `game_name`, with dedicated `information/` and `evaluation/` subfolders:

```text
gs://<GCS_BUCKET_NAME>/
├── phoneme_dash/                              # matches game_name="phoneme_dash"
│   ├── information/                           # all files recursively merged -> game_info
│   │   ├── game_purpose.md
│   │   └── research/
│   │       └── foundation.pdf
│   └── evaluation/                            # all files recursively merged -> game_metric_evaluation
│       ├── metric_evaluation.docx
│       └── brackets/
│           └── age_tables.xlsx
└── pattern_quest/
    ├── information/
    │   └── overview.txt
    └── evaluation/
        └── scoring_rubric.md
```

- **Full-Document Markdown (No Chunking)**: `.pdf`, `.docx`, `.pptx`, `.xlsx`, `.html`, `.csv`, `.asciidoc` are converted whole-document via Docling (`TableFormerMode.ACCURATE` + `do_formula_enrichment=True`) preserving complete tables and LaTeX formulas.

---

## 5. Database Configuration (PostgreSQL or MySQL)

[src/dyxi_ingest/database_store.py](../src/dyxi_ingest/database_store.py) supports **both** PostgreSQL (`pg8000`) and MySQL (`pymysql`) with two connection modes:

### Mode A: Google Cloud SQL Unix Socket (Recommended on Cloud Run)
Set non-secret env vars (`DB_DIALECT=postgresql` or `mysql`, `DB_NAME`, `DB_USER`, `DB_INSTANCE_CONNECTION_NAME=dyxi-502320:europe-west4:<instance>`), attach `--set-cloudsql-instances`, and store `DB_PASSWORD` in Secret Manager (`dyxi-db-password`).

### Mode B: External TCP `DATABASE_URL` (Supabase, Neon, RDS, Cloud SQL IP)
Store the full connection URI in Secret Manager (`dyxi-database-url`):
- PostgreSQL: `postgresql://user:pass@host:5432/game_evaluation_stage?sslmode=require`
- MySQL: `mysql://user:pass@host:3306/game_evaluation_stage`

### Schema DDL & ERD
- PostgreSQL DDL: [sql/postgresql_create_tables.sql](../sql/postgresql_create_tables.sql)
- MySQL 8+ DDL: [sql/mysql_create_tables.sql](../sql/mysql_create_tables.sql)
- Entity Relationship Diagram: [docs/database_erd.md](database_erd.md)
- Output JSON Contract: [docs/EVALUATION_OUTPUT_SPEC.md](EVALUATION_OUTPUT_SPEC.md)

Preview or apply the schema locally:
```powershell
uv run python scripts/create_db_tables.py --dry-run --dialect postgresql
uv run python scripts/create_db_tables.py --dry-run --dialect mysql
uv run python scripts/create_db_tables.py
```

---

## 6. Secret Manager & `.env`-First Config Resolution

[config.py](../config.py) checks whether the root `.env` file exists:
1. **Local Development (`.env` exists)**: Loads settings from `.env` + OS env (never calls Secret Manager).
2. **Cloud Run / Production (`.env` absent, excluded by `.dockerignore`)**: Loads settings from Cloud Run env vars and fetches any unset credentials from Google Cloud Secret Manager via ADC:

| Config Field | Cloud Run Env Var | Override Env Var | Default Secret Manager ID |
| --- | --- | --- | --- |
| `gemini_api_key` | `GEMINI_API_KEY` | `SM_SECRET_GEMINI_API_KEY` | `gemini-api-key` |
| `openai_api_key` | `OPENAI_API_KEY` | `SM_SECRET_OPENAI_API_KEY` | `openai-api-key` |
| `deepseek_api_key` | `DEEPSEEK_API_KEY` | `SM_SECRET_DEEPSEEK_API_KEY` | `deepseek-api-key` |
| `api_key` | `API_KEY` | `SM_SECRET_API_KEY` | `dyxi-api-key` |
| `database_url` | `DATABASE_URL` | `SM_SECRET_DATABASE_URL` | `dyxi-database-url` |
| `db_password` | `DB_PASSWORD` | `SM_SECRET_DB_PASSWORD` | `dyxi-db-password` |

Sync `.env` secrets and non-secret config directly from Windows PowerShell:
```powershell
# Preview first
.\scripts\sync_env_to_cloud_run.ps1 -DryRun

# Upload populated secrets to Secret Manager, grant IAM, and update Cloud Run
.\scripts\sync_env_to_cloud_run.ps1
```

---

## 7. Deploying to Google Cloud Run

### Option A: Cloud Build Pipeline (with One-Time Bootstrap Job)
```powershell
# Preview command
.\scripts\deploy_cloud_run.ps1 -DryRun

# Deploy with Cloud SQL PostgreSQL
.\scripts\deploy_cloud_run.ps1 `
  -DbDialect "postgresql" `
  -CloudSqlInstance "dyxi-502320:europe-west4:dyxi-pg"

# Or deploy with external TCP MySQL / PostgreSQL (DATABASE_URL in Secret Manager)
.\scripts\deploy_cloud_run.ps1 -DbDialect "mysql"
```

### Option B: Direct `gcloud builds submit`
```bash
gcloud builds submit \
  --config cloudbuild.yaml \
  --polling-interval=10 \
  --substitutions="_REGION=${REGION},_GCS_BUCKET_NAME=${GCS_BUCKET_NAME},_DB_DIALECT=postgresql,_DB_NAME=game_evaluation_stage,_DB_USER=postgres,_CLOUD_SQL_INSTANCE=dyxi-502320:europe-west4:dyxi-pg"
```

---

## 8. Post-Deployment Verification

```bash
SERVICE_URL="$(gcloud run services describe dyxi-ingest --project dyxi-502320 --region europe-west4 --format='value(status.url)')"
ID_TOKEN="$(gcloud auth print-identity-token)"
API_KEY="$(gcloud secrets versions access latest --project dyxi-502320 --secret=dyxi-api-key)"

# 1. Liveness & readiness probes
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/health"
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/ready"

# 2. Evaluate gameplay (GCS -> LiteLLM -> PostgreSQL/MySQL 11 tables)
curl -fsS -X POST "${SERVICE_URL}/evaluate" \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "X-API-Key: ${API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "smoke_user_1",
    "game_name": "phoneme_dash",
    "game_id": "phoneme_dash_v1",
    "game_payload": {
      "child_info": {"age": 8},
      "accuracy": 0.82,
      "avg_response_latency_ms": 2300
    }
  }'

# 3. Read active (is_deprecated=FALSE) evaluations
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" -H "X-API-Key: ${API_KEY}" "${SERVICE_URL}/read/smoke_user_1"
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" -H "X-API-Key: ${API_KEY}" "${SERVICE_URL}/read/smoke_user_1/phoneme_dash_v1"

# 4. Soft-deprecate all active evaluations for smoke_user_1
curl -fsS -X PATCH -H "Authorization: Bearer ${ID_TOKEN}" -H "X-API-Key: ${API_KEY}" "${SERVICE_URL}/deprecate/smoke_user_1"
```
