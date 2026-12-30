# dyxi_ingest — Child Gameplay Assessment & Ingestion Service

`dyxi_ingest` is a FastAPI + LiteLLM + Google Cloud Storage + Google BigQuery backend service that evaluates child gameplay sessions against game-specific educational documentation and metric rubrics, stores normalized evaluation records in BigQuery, and serves active evaluation history over secured REST endpoints.

---

## Table of Contents

1. [Architecture & Data Flow](#1-architecture--data-flow)
2. [Project Structure](#2-project-structure)
3. [Prerequisites & Environment Setup](#3-prerequisites--environment-setup)
4. [Configuration Reference (`.env`)](#4-configuration-reference-env)
5. [Required Scripts & Commands](#5-required-scripts--commands)
6. [API Reference & Examples](#6-api-reference--examples)
7. [Programmatic Python Usage](#7-programmatic-python-usage)
8. [BigQuery Schema & ERD](#8-bigquery-schema--erd)
9. [Security Architecture](#9-security-architecture)
10. [Operational Notes & Troubleshooting](#10-operational-notes--troubleshooting)

---

## 1. Architecture & Data Flow

```mermaid
flowchart LR
    Client["Client / Game Backend"] -->|POST /evaluate + X-API-Key| API["FastAPI (src/web/main.py)"]
    API -->|1. Validate & Rate-Limit| Sec["Security Layer (src/web/security.py)"]
    API -->|2. Recursive Read by game_name| GCS["Google Cloud Storage\n(PDF, DOCX, MD, Text)"]
    GCS -->|3. XML-Fenced Context| Prompts["Prompt Templates\n(src/dyxi_ingest/prompts.py)"]
    Prompts -->|4. Static System + Variable User Prompt| Router["LiteLLM Router\nPrimary: gemini-3.5-flash-lite\nFallbacks (least-busy): gpt-6-luna, deepseek-v4-flash"]
    Router -->|5. Validated 4-Key JSON| BQ["Google BigQuery\n(11 Normalized Tables)"]
    Client -->|GET /read/user_id\nGET /read/user_id/game_id| API
    API -->|Parameterized CTE + LEFT JOIN\nWHERE is_deprecated = FALSE| BQ
    Client -->|PATCH /deprecate/user_id| API
    API -->|Parameterized UPDATE\nis_deprecated = TRUE| BQ
```

### How an Evaluation Works

1. A client sends `POST /evaluate` with `user_id`, `game_name`, optional `game_id` (defaults to `game_name`), and `game_payload`.
2. FastAPI authenticates `X-API-Key`, applies per-IP/user rate limits, and validates payload byte size and JSON nesting depth.
3. `read_gcs_folder_recursive(game_name)` recursively reads all supported documents (`.pdf`, `.docx`, `.pptx`, `.xlsx`, `.html`, `.csv`, `.md`, and plain text) in the matching GCS folder and all subfolders using **Docling** (zero chunking, `TableFormerMode.ACCURATE` for unbroken tables, `do_formula_enrichment=True` for LaTeX formulas) exported as clean full-context Markdown. Metric/rubric files are routed to `game_metric_evaluation` while general game documents go to `game_info`.
4. `acall_llm` sends the static `SYSTEM_PROMPT` and variable-rendered `USER_PROMPT_TEMPLATE` through a `litellm.Router` configured with `gemini/gemini-3.5-flash-lite` as **primary** and `openai/gpt-6-luna` + `deepseek/deepseek-v4-flash` as a `**least-busy` fallback pool**.
5. The LLM response is parsed and validated against the four required top-level keys (`user_challenge`, `evaluation`, `resolution`, `reason`), normalized across common LLM list variations, and inserted into 11 connected BigQuery tables with `user_id`, `game_id`, `created_at` (UTC), and `is_deprecated = FALSE`.

---

## 2. Project Structure

```text
dyxi_ingest/
├── config.py                       # Root pydantic-settings config consuming .env
├── .env                            # Local secrets & environment variables (gitignored)
├── .env.example                    # Template documenting all supported env vars
├── .python-version                 # Pins Python 3.15.3
├── pyproject.toml                  # Project metadata & uv dependencies
├── requirements.txt                # Exported pinned dependency locklist
├── uv.lock                         # Reproducible uv lockfile
├── bigquery_erd.png                # High-DPI Entity Relationship Diagram (11 tables)
├── docs/
│   └── bigquery_erd.md             # Mermaid ERD & JSON-to-table mapping reference
├── sql/
│   └── bigquery_create_tables.sql  # BigQuery DDL (dataset, 11 tables, PK/FK, is_deprecated)
├── scripts/
│   └── create_bq_tables.py         # CLI runner to preview/execute BigQuery DDL
└── src/
    ├── dyxi_ingest/
    │   ├── __init__.py             # Public package exports
    │   ├── llm.py                  # LiteLLM Router (primary + least-busy fallbacks) & call helpers
    │   ├── prompts.py              # Verbose static SYSTEM_PROMPT & 6-section USER_PROMPT_TEMPLATE
    │   ├── gcs_reader.py           # Secure recursive GCS PDF/DOCX/MD/text extractor
    │   └── bigquery_store.py       # Normalized 11-table insert, JOIN read queries & deprecation
    └── web/
        ├── __init__.py             # Exports FastAPI `app` and `create_app`
        ├── config.py               # Re-exports root `config.py` singleton
        ├── security.py             # API key auth, rate limiter, payload guards, JSON validation
        ├── main.py                 # FastAPI app, middleware, /evaluate, /read, /deprecate routes
        └── routers/
            ├── __init__.py
            └── health.py           # Lightweight GET /health liveness probe
```

---

## 3. Prerequisites & Environment Setup

### Requirements

- **Python**: `3.15.3` (managed automatically by `uv`)
- `**uv**`: `0.14.0+`
- **Google Cloud Project** with:
  - A GCS bucket containing one folder per `game_name` (each folder may contain nested subfolders of `.pdf`, `.docx`, `.md`, `.txt`, or other text files).
  - A BigQuery dataset (created automatically by `scripts/create_bq_tables.py`).
  - Either Application Default Credentials (`gcloud auth application-default login`) or a Service Account JSON key with GCS Object Viewer + BigQuery Data Editor / Job User permissions.
- **LLM API Keys** for Gemini (primary), OpenAI (fallback), and DeepSeek (fallback).

### Install Dependencies

```powershell
# Using uv (recommended)
uv sync

# Or using pip + requirements.txt inside an existing virtual environment
pip install -r requirements.txt
```

### Activate Virtual Environment (Optional)

```powershell
.\.venv\Scripts\Activate.ps1
```

---

## 4. Configuration Reference (`.env`)

Copy [.env.example](.env.example) to `.env` and fill in your credentials and limits:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required for primary)* | Google AI Studio API key for `gemini/gemini-3.5-flash-lite` |
| `OPENAI_API_KEY` | *(required for fallback)* | OpenAI API key for `openai/gpt-6-luna` |
| `DEEPSEEK_API_KEY` | *(required for fallback)* | DeepSeek API key for `deepseek/deepseek-v4-flash` |
| `PRIMARY_LLM_MODEL` | `gemini/gemini-3.5-flash-lite` | Primary LiteLLM model identifier |
| `FALLBACK_OPENAI_MODEL` | `openai/gpt-6-luna` | First fallback model in the `least-busy` pool |
| `FALLBACK_DEEPSEEK_MODEL` | `deepseek/deepseek-v4-flash` | Second fallback model in the `least-busy` pool |
| `LLM_ROUTING_STRATEGY` | `least-busy` | LiteLLM Router strategy for the fallback pool |
| `LLM_NUM_RETRIES` | `2` | Retries per deployment before failover/error |
| `LLM_TIMEOUT` | `60.0` | Per-request LLM timeout in seconds |
| `LLM_ALLOWED_FAILS` | `2` | Failures before cooling down a deployment |
| `LLM_COOLDOWN_TIME` | `30.0` | Deployment cooldown duration in seconds |
| `GCS_BUCKET_NAME` | `None` | GCS bucket storing `<game_name>/` folders |
| `GCS_PROJECT_ID` | `None` | GCP project ID for GCS (also fallback for BigQuery) |
| `GCS_CREDENTIALS_PATH` | `None` | Optional path to Service Account JSON (omit to use ADC) |
| `GCS_BASE_PREFIX` | `""` | Optional root prefix inside bucket (e.g. `games`) |
| `GCS_MAX_FILES` | `50` | Maximum files extracted per game folder |
| `GCS_MAX_FILE_SIZE_BYTES` | `10485760` (10 MiB) | Max per-file size checked before download |
| `GCS_MAX_TOTAL_BYTES` | `52428800` (50 MiB) | Max total bytes downloaded per request |
| `GCS_MAX_CONTEXT_CHARS` | `1000000` (`0` = unlimited) | Full-context Markdown character budget (truncates only on safe non-table/non-formula boundaries if exceeded) |
| `DOCLING_DO_TABLE_STRUCTURE` | `true` | Enable Docling TableFormer table structure reconstruction |
| `DOCLING_TABLE_MODE` | `accurate` | `TableFormerMode.ACCURATE` (`accurate` or `fast`) for zero broken tables |
| `DOCLING_DO_FORMULA_ENRICHMENT` | `true` | Extract mathematical & scoring formulas as LaTeX in Markdown |
| `DOCLING_DO_OCR` | `false` | Optional OCR toggle for scanned PDFs |
| `DOCLING_DOCUMENT_TIMEOUT` | `120.0` | Per-document Docling conversion timeout in seconds |
| `DOCLING_ARTIFACTS_PATH` | `None` | Optional path to pre-downloaded Docling model artifacts for fast Cloud Run cold starts |
| `GCS_MAX_PDF_PAGES` | `200` | Max pages extracted per PDF |
| `GCS_MAX_DOCX_UNCOMPRESSED_BYTES` | `26214400` (25 MiB) | Zip-bomb ceiling for `.docx` extraction |
| `GCS_DOWNLOAD_TIMEOUT` | `30.0` | Per-blob download timeout in seconds |
| `BQ_PROJECT_ID` | `GCS_PROJECT_ID` / ADC | GCP project ID for BigQuery (authenticates via Cloud Run Service Account ADC, no key files) |
| `BQ_DATASET_ID` | `None` | Target BigQuery dataset (e.g. `dyxi_evaluations`) |
| `BQ_LOCATION` | `US` | BigQuery dataset & query location (`US`, `EU`, `europe-west4`, etc.) |
| `BQ_QUERY_TIMEOUT` | `60.0` | Timeout in seconds for BigQuery DDL and query jobs |
| `BQ_ENABLED` | `true` | Automatically insert `/evaluate` outputs into BigQuery |
| `API_KEY` | `None` | Shared secret verified against `X-API-Key` header |
| `REQUIRE_API_KEY` | `true` | Fail-closed auth guard (`503` if `API_KEY` is unset) |
| `MAX_PAYLOAD_BYTES` | `524288` (512 KiB) | Max serialized size for `game_payload` |
| `MAX_PAYLOAD_DEPTH` | `10` | Max JSON nesting depth for `game_payload` |
| `RATE_LIMIT_REQUESTS` | `30` | Requests allowed per window per IP + `user_id` |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Sliding-window duration in seconds |
| `HOST` / `PORT` / `DEBUG` | `127.0.0.1` / `8000` / `false` | Uvicorn bind address, port, and reload flag |
| `CORS_ORIGINS` | `["http://localhost:3000"]` | Allowed CORS origins (JSON list in `.env`) |

---

## 5. Required Scripts & Commands

### Step 1: Preview & Create BigQuery Tables

Before running the API for the first time (or after schema updates such as adding `is_deprecated`), run the BigQuery DDL setup script:

```powershell
# 1. Preview the rendered BigQuery SQL DDL (reads BQ_PROJECT_ID, BQ_DATASET_ID, BQ_LOCATION from .env)
uv run python scripts/create_bq_tables.py --dry-run

# 2. Execute DDL against BigQuery (idempotent: creates dataset, all 11 tables, PK/FK constraints, and is_deprecated column)
uv run python scripts/create_bq_tables.py
```

Alternatively, you can replace `{{PROJECT_ID}}`, `{{DATASET_ID}}`, and `{{LOCATION}}` inside [sql/bigquery_create_tables.sql](sql/bigquery_create_tables.sql) and execute it directly in the Google Cloud BigQuery Console.

### Step 2: Run the FastAPI Application

```powershell
# Development mode with auto-reload
uv run fastapi dev src/web/main.py

# Or run with Uvicorn directly
uv run uvicorn web.main:app --host 127.0.0.1 --port 8000 --reload

# Production-style run (no reload, multiple workers)
uv run uvicorn web.main:app --host 0.0.0.0 --port 8000 --workers 4
```

Interactive OpenAPI (Swagger) documentation is available at `http://127.0.0.1:8000/docs`.

### Step 3: One-Time Production Bootstrap & Google Cloud Run Deployment

> For the complete step-by-step GCP architecture, IAM roles, Secret Manager setup, Cloud Run tuning, verification runbook, rollback procedure, and troubleshooting guide, see **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**.

[scripts/prod_bootstrap.py](scripts/prod_bootstrap.py) is a **one-shot deployment bootstrap script** designed to run **once per deployment** (via a single-task Google Cloud Run Job in [cloudbuild.yaml](cloudbuild.yaml)), **not** on every autoscaled container cold start:
1. Checks whether the BigQuery dataset (`BQ_DATASET_ID`), all 11 normalized tables, and the `is_deprecated` column exist — and automatically creates/migrates them if missing.
2. Verifies that `GEMINI_API_KEY`, `OPENAI_API_KEY`, and `DEEPSEEK_API_KEY` are configured (and non-placeholder), failing fast with a non-zero exit code and a Google Cloud Error Reporting structured JSON error on `stderr` if any key is missing.

```powershell
# Run locally or inside a one-time Cloud Run Job (exits 0 on success, 1 on failure)
uv run python scripts/prod_bootstrap.py
```

#### Deploying to Google Cloud Run (Bootstrap Runs Once Per Deployment)
1. **Grant the Cloud Run runtime Service Account** least-privilege IAM roles (no JSON key files needed — Cloud Run uses Application Default Credentials automatically):
   - `roles/bigquery.dataEditor` (read/write tables and create dataset/tables)
   - `roles/bigquery.jobUser` (run BigQuery DDL, SELECT JOIN, and DML UPDATE jobs)
   - `roles/storage.objectViewer` (read game documentation from GCS)
   - `roles/secretmanager.secretAccessor` (read LLM and API secrets)
2. **Deploy via [cloudbuild.yaml](cloudbuild.yaml)** (builds image -> executes `dyxi-ingest-bootstrap` Cloud Run Job **once** with `--tasks 1 --max-retries 0 --wait` -> deploys `dyxi-ingest` Cloud Run Service running Uvicorn only if bootstrap succeeds):
   ```bash
   gcloud builds submit --config cloudbuild.yaml --polling-interval=10 \
     --substitutions=_REGION=europe-west1,_GCS_BUCKET_NAME=your-bucket,_BQ_DATASET_ID=dyxi_evaluations,_BQ_LOCATION=EU
   ```
3. **Or run the two-step manual deploy** (Bootstrap Job once, then Service):
   ```bash
   IMAGE="europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/dyxi-ingest/dyxi-ingest:v1"
   gcloud builds submit --polling-interval=10 --tag "$IMAGE" .

   # Step A: Execute prod_bootstrap.py ONCE as a Cloud Run Job
   gcloud run jobs deploy dyxi-ingest-bootstrap \
     --image "$IMAGE" --region europe-west1 \
     --service-account dyxi-ingest-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com \
     --command python --args scripts/prod_bootstrap.py \
     --tasks 1 --max-retries 0 \
     --set-env-vars "GCS_BUCKET_NAME=your-bucket,GCS_PROJECT_ID=YOUR_PROJECT_ID,BQ_PROJECT_ID=YOUR_PROJECT_ID,BQ_DATASET_ID=dyxi_evaluations,BQ_LOCATION=EU,REQUIRE_API_KEY=true" \
     --set-secrets "GEMINI_API_KEY=gemini-api-key:latest,OPENAI_API_KEY=openai-api-key:latest,DEEPSEEK_API_KEY=deepseek-api-key:latest,API_KEY=dyxi-api-key:latest"

   gcloud run jobs execute dyxi-ingest-bootstrap --region europe-west1 --wait

   # Step B: Deploy the Cloud Run Service ONLY after Step A succeeds
   gcloud run deploy dyxi-ingest \
     --image "$IMAGE" --region europe-west1 \
     --service-account dyxi-ingest-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com \
     --port 8080 \
     --set-env-vars "GCS_BUCKET_NAME=your-bucket,GCS_PROJECT_ID=YOUR_PROJECT_ID,BQ_PROJECT_ID=YOUR_PROJECT_ID,BQ_DATASET_ID=dyxi_evaluations,BQ_LOCATION=EU,REQUIRE_API_KEY=true" \
     --set-secrets "GEMINI_API_KEY=gemini-api-key:latest,OPENAI_API_KEY=openai-api-key:latest,DEEPSEEK_API_KEY=deepseek-api-key:latest,API_KEY=dyxi-api-key:latest" \
     --no-allow-unauthenticated
   ```

### Step 4: Keep `requirements.txt` Synchronized After Adding Packages

```powershell
uv add <package-name>
uv export --format requirements-txt --no-hashes --no-emit-project -o requirements.txt
```

---

## 6. API Reference & Examples

All endpoints under `/evaluate`, `/read/*`, and `/deprecate/*` require the `X-API-Key` header matching `API_KEY` in `.env`.

### 6.1 Health & Service Info (Unauthenticated)

```powershell
curl http://127.0.0.1:8000/
curl http://127.0.0.1:8000/health
```

### 6.2 `POST /evaluate` — Evaluate Gameplay & Store in BigQuery

Recursively reads all files inside GCS folder `<GCS_BASE_PREFIX>/<game_name>/`, calls LiteLLM, validates the 4-key JSON output, and inserts normalized rows across all 11 BigQuery tables (`is_deprecated = FALSE`).

**PowerShell Example:**

```powershell
$headers = @{
    "Content-Type" = "application/json"
    "X-API-Key"    = "your-api-key"
}

$body = @{
    user_id      = "child_101"
    child_age    = 8
    game_name    = "phoneme_dash"
    game_id      = "phoneme_dash_v1"   # optional; defaults to game_name
    game_payload = @{
        child_info = @{
            grade            = 3
            primary_language = "English"
        }
        child_gameplay_metric = @{
            accuracy                   = 0.74
            task_completion_consistency = "Variable across similar tasks"
            task_abandonment           = 3
            avg_response_latency_ms    = 2850
        }
        previous_evaluation = $null
        external_evaluation_parameters = "Prioritize sustained attention and phonological decoding speed."
    }
} | ConvertTo-Json -Depth 6

Invoke-RestMethod -Uri "http://127.0.0.1:8000/evaluate" -Method Post -Headers $headers -Body $body
```

**Response (`200 OK`):**

```json
{
  "evaluation_id": "6f8a92c1-4c2b-4a8e-9b7e-1e3c4d5f6a7b",
  "created_at": "2026-12-28T09:30:00+00:00",
  "user_id": "child_101",
  "game_id": "phoneme_dash_v1",
  "game_name": "phoneme_dash",
  "files_processed": [
    "overview.md",
    "rubrics/metrics_evaluation.docx",
    "research/foundation.pdf"
  ],
  "context_truncated": false,
  "stored_in_bigquery": true,
  "bq_inserted_counts": {
    "evaluations": 1,
    "user_challenges": 1,
    "challenge_evidence": 2,
    "evaluation_strengths": 1,
    "evaluation_areas_for_improvement": 1,
    "improvement_supporting_metrics": 2,
    "evaluation_metric_analyses": 1,
    "evaluation_limitations": 1,
    "evaluation_resolutions": 1,
    "evaluation_reasons": 1,
    "reason_alternative_explanations": 3
  },
  "evaluation_result": {
    "user_challenge": [ ... ],
    "evaluation": { ... },
    "resolution": [ ... ],
    "reason": { ... }
  }
}
```

### 6.3 `GET /read/{user_id}` — Read All Active Evaluations for a User

Retrieves all evaluations for `user_id` across all games **only where `is_deprecated = FALSE**`, joined from all 11 BigQuery tables into the exact 4-key JSON contract.

```powershell
curl.exe -H "X-API-Key: your-api-key" "http://127.0.0.1:8000/read/child_101?limit=20&offset=0"
```

### 6.4 `GET /read/{user_id}/{game_id}` — Read Active Evaluations for a User & Game

Retrieves all active (`is_deprecated = FALSE`) evaluations matching both `user_id` and `game_id`.

```powershell
curl.exe -H "X-API-Key: your-api-key" "http://127.0.0.1:8000/read/child_101/phoneme_dash_v1?limit=20&offset=0"
```

**Response Format (`GET /read/{user_id}` and `GET /read/{user_id}/{game_id}`):**

```json
{
  "user_id": "child_101",
  "game_id": "phoneme_dash_v1",
  "count": 1,
  "limit": 20,
  "offset": 0,
  "evaluations": [
    {
      "user_challenge": [
        {
          "challenge": "Difficulty maintaining sustained attention",
          "category": "Executive Function",
          "associated_condition": "ADHD",
          "evidence": [
            {
              "metric": "task_completion_consistency",
              "observed_result": "Variable performance across similar tasks",
              "interpretation": "Performance consistency is below the documented age-specific expectation"
            }
          ],
          "confidence": "MODERATE"
        }
      ],
      "evaluation": {
        "overall_assessment": "...",
        "age_consideration": "...",
        "strengths": [{ "area": "...", "observation": "..." }],
        "areas_for_improvement": [
          { "area": "...", "observation": "...", "supporting_metrics": ["..."] }
        ],
        "metric_analysis": [
          { "metric": "...", "observed_value": "...", "evaluation_bracket": "...", "interpretation": "..." }
        ],
        "learning_progress": { "status": "INSUFFICIENT_DATA", "observation": "..." },
        "limitations": ["..."]
      },
      "resolution": [
        {
          "target_area": "...",
          "recommendation": "...",
          "objective": "...",
          "rationale": "...",
          "priority": "HIGH"
        }
      ],
      "reason": {
        "assessment_basis": "...",
        "inference_explanation": "...",
        "alternative_explanations": ["..."],
        "age_and_developmental_consideration": "...",
        "scientific_basis": "...",
        "confidence_limitation": "..."
      }
    }
  ]
}
```

### 6.5 `PATCH /deprecate/{user_id}` — Soft-Deprecate Active Evaluations for a User

Updates all records in `evaluations` where `user_id = @user_id` and `is_deprecated = FALSE` to `is_deprecated = TRUE`. Once deprecated, those evaluations are excluded from all `/read` queries.

```powershell
curl.exe -X PATCH -H "X-API-Key: your-api-key" "http://127.0.0.1:8000/deprecate/child_101"
```

**Response (`200 OK`):**

```json
{
  "user_id": "child_101",
  "deprecated_count": 2
}
```

---

## 7. Programmatic Python Usage

All core capabilities are also importable directly from `dyxi_ingest`:

```python
import json
from dyxi_ingest import (
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    call_llm,
    deprecate_user_evaluations,
    format_evaluation_variables,
    insert_evaluation_records,
    read_evaluations_by_user,
    read_gcs_folder_recursive,
)

# 1. Recursively extract game documentation from GCS
gcs_ctx = read_gcs_folder_recursive("phoneme_dash")
game_info_ctx, metric_ctx = gcs_ctx.split_game_and_metric_context()

# 2. Format user prompt variables & invoke LiteLLM (Gemini primary -> GPT/DeepSeek least-busy fallback)
variables = format_evaluation_variables(
    child_info={"user_id": "child_101", "age": 8},
    game_info=game_info_ctx,
    game_metric_evaluation=metric_ctx,
    child_gameplay_metric={"accuracy": 0.78, "latency_ms": 2400},
)
raw_json = call_llm(SYSTEM_PROMPT, USER_PROMPT_TEMPLATE, variables)
evaluation_data = json.loads(raw_json)

# 3. Persist normalized records into all 11 BigQuery tables
insert_result = insert_evaluation_records(
    user_id="child_101",
    game_id="phoneme_dash",
    evaluation_payload=evaluation_data,
)
print("Stored evaluation:", insert_result.evaluation_id, insert_result.inserted_counts)

# 4. Read active (is_deprecated=FALSE) evaluations via SQL JOINs
history = read_evaluations_by_user(user_id="child_101", game_id="phoneme_dash")

# 5. Deprecate all active evaluations for a user
updated = deprecate_user_evaluations(user_id="child_101")
print(f"Deprecated {updated} evaluations")
```

---

## 8. BigQuery Schema & ERD

Every list keyword in the LLM JSON response (including nested lists `evidence[]` and `supporting_metrics[]`) is stored in its own normalized table linked by surrogate UUID primary/foreign keys (`NOT ENFORCED`), with `user_id`, `game_id`, and `created_at` on every table (`PARTITION BY DATE(created_at)`, `CLUSTER BY user_id, game_id`).

- Full Mermaid ERD & table mapping: [docs/bigquery_erd.md](docs/bigquery_erd.md)
- High-resolution visual diagram: [bigquery_erd.png](bigquery_erd.png)
- BigQuery DDL script: [sql/bigquery_create_tables.sql](sql/bigquery_create_tables.sql)

---

## 9. Security Architecture

| Threat | Defense Implemented |
| --- | --- |
| **Unauthorized Access / Denial of Wallet** | Fail-closed `X-API-Key` auth (`hmac.compare_digest`), per-IP + per-`user_id` sliding-window rate limiter (`429` + `Retry-After`) |
| **Path Traversal & GCS Prefix Escape** | Strict regex allowlist on `user_id`, `game_name`, `game_id`; trailing-slash GCS prefix normalization (`game/` never matches `game_v2/`); per-blob containment verification |
| **SQL / DDL Injection** | 100% parameterized BigQuery queries (`ScalarQueryParameter` / `ArrayQueryParameter`); strict identifier regex validation on `BQ_PROJECT_ID`, `BQ_DATASET_ID`, and `BQ_LOCATION` |
| **Prompt Injection** | Static `SYSTEM_PROMPT` never formatted; control chars stripped; closing XML tags escaped; GCS docs and `game_payload` wrapped in `<untrusted_document>` / `<untrusted_gameplay_payload>` boundaries; strict 4-key JSON output validation |
| **Memory DoS & Zip Bombs** | Pre-download `blob.size` check, file count & total byte caps, DOCX zip entry/uncompressed-size/compression-ratio checks before parsing, PDF page cap, context-char cap, HTTP `Content-Length` + JSON size/nesting-depth caps |
| **Secret & PII Leakage** | Blocked secret/binary extensions (`.env`, `.pem`, `.key`, etc.); sanitized HTTP errors without stack traces/bucket names; `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` on `/evaluate`, `/read`, and `/deprecate` |

---

## 10. Operational Notes & Troubleshooting

- `**503 Authentication is not configured on the server**`: `REQUIRE_API_KEY=true` (fail-closed default) requires `API_KEY` to be set in `.env`.
- `**503 Document storage service is not properly configured**`: Set `GCS_BUCKET_NAME` and GCP credentials (`GCS_CREDENTIALS_PATH` or ADC) in `.env`.
- **BigQuery Streaming Buffer Notice on `PATCH /deprecate/{user_id}**`: Rows inserted via BigQuery's legacy streaming API (`insert_rows_json`) remain in BigQuery's streaming buffer for up to ~30 minutes. BigQuery DML `UPDATE` statements can only modify rows once flushed from the streaming buffer; if you update immediately after a streaming insert, BigQuery may return a streaming-buffer error until the buffer flushes.
- **No readable files (`404`) on `/evaluate**`: Verify that `<GCS_BASE_PREFIX>/<game_name>/` exists in `GCS_BUCKET_NAME` and contains at least one supported text/PDF/DOCX/Markdown file.

&nbsp;