# dyxi_ingest — Production Deployment Guide (Google Cloud Run)

This is the complete, architecture-aligned deployment runbook for `**dyxi_ingest**` on **Google Cloud Platform (GCP)** using:

- **Cloud Build** ([cloudbuild.yaml](../cloudbuild.yaml)) + **PowerShell Deploy Wrapper** ([scripts/deploy_cloud_run.ps1](../scripts/deploy_cloud_run.ps1))
- **Artifact Registry** (immutable container images built from [Dockerfile](../Dockerfile))
- **Cloud Run Built-in Service Account Identity (ADC)** (`google.auth.default()`) for **zero-key-file** authentication to BigQuery and GCS
- **Google Secret Manager** for LLM provider keys (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`) and `API_KEY`
- **One-Time Cloud Run Bootstrap Job** (`dyxi-ingest-bootstrap` running [scripts/prod_bootstrap.py](../scripts/prod_bootstrap.py)) executed **once per deployment**
- **Autoscaling Cloud Run Service** (`dyxi-ingest` running Uvicorn + FastAPI with self-hosted Swagger UI)

---

## Table of Contents

1. [End-to-End Architecture](#1-end-to-end-architecture)
2. [Pre-Deployment Checklist](#2-pre-deployment-checklist)
3. [GCP Project & API Enablement](#3-gcp-project--api-enablement)
4. [Service Accounts & Least-Privilege IAM (ADC — Zero Key Files)](#4-service-accounts--least-privilege-iam-adc--zero-key-files)
5. [Artifact Registry & GCS Bucket Setup](#5-artifact-registry--gcs-bucket-setup)
6. [Secret Manager Setup](#6-secret-manager-setup)
7. [BigQuery Schema & One-Time Bootstrap Flow](#7-bigquery-schema--one-time-bootstrap-flow)
8. [Deploying with the Deployment Script & Cloud Build](#8-deploying-with-the-deployment-script--cloud-build)
9. [Manual Step-by-Step Deployment (Without Cloud Build YAML)](#9-manual-step-by-step-deployment-without-cloud-build-yaml)
10. [Local Development with ADC (Zero Key Files)](#10-local-development-with-adc-zero-key-files)
11. [Cloud Run Runtime Tuning & Security Hardening](#11-cloud-run-scaling-probes--security-hardening)
12. [Post-Deployment Verification Runbook](#12-post-deployment-verification-runbook)
13. [Observability, Rollbacks & Secret Rotation](#13-observability-rollbacks--secret-rotation)
14. [Troubleshooting Matrix](#14-troubleshooting-matrix)

---

## 1. End-to-End Architecture

```mermaid
flowchart TB
    subgraph Deploy["1. Deployment Pipeline — Runs ONCE Per Release"]
        Dev["scripts/deploy_cloud_run.ps1\nor Git Trigger"] --> CB["Google Cloud Build\n(cloudbuild.yaml)"]
        CB -->|"Step 1-2: Build & Push\n:${BUILD_ID} + :latest"| AR["Artifact Registry\n(dyxi-ingest)"]
        CB -->|"Step 3-4: Upsert & Execute ONCE\n--tasks 1 --max-retries 0 --wait"| Job["Cloud Run Job\ndyxi-ingest-bootstrap\n(scripts/prod_bootstrap.py)"]
        Job -->|"ADC: Check/Create Dataset,\n11 Tables & is_deprecated"| BQ
        Job -->|"Verify GEMINI, OPENAI,\nDEEPSEEK Keys"| SM
        CB -->|"Step 5: Deploy ONLY if\nBootstrap Exits 0"| CR
    end

    subgraph Runtime["2. Autoscaling Runtime — Zero Bootstrap on Cold Start"]
        Caller["Game Backend / Client"] -->|"HTTPS + IAM Token + X-API-Key"| CR["Cloud Run Service\ndyxi-ingest\n(Uvicorn + FastAPI + Local Swagger UI)"]
        CR -->|"POST /evaluate:\nRecursive GCS Read by game_name"| GCS["Google Cloud Storage\n(PDF, DOCX, MD, Text)"]
        CR -->|"Static SYSTEM_PROMPT +\n6-Section USER_PROMPT_TEMPLATE"| Router["LiteLLM Router"]
        Router -->|"Primary"| Gemini["Gemini\ngemini-3.5-flash-lite"]
        Router -.->|"Fallback (least-busy)"| GPT["OpenAI\ngpt-6-luna"]
        Router -.->|"Fallback (least-busy)"| DeepSeek["DeepSeek\ndeepseek-v4-flash"]
        CR -->|"ADC: Insert 11 Normalized Tables\nGET /read (CTE+LEFT JOIN, is_deprecated=FALSE)\nPATCH /deprecate/{user_id}"| BQ["Google BigQuery\n(11 Tables, Partitioned & Clustered)"]
    end

    subgraph IdentityObs["3. Identity, Secrets & Observability"]
        SA["Cloud Run Runtime SA\ndyxi-ingest-sa\n(ADC — Zero Key Files)"] -.->|"Built-in Identity"| Job
        SA -.->|"Built-in Identity"| CR
        SM["Google Secret Manager\n(LLM Keys + API_KEY)"] -.->|"Env Injection"| Job
        SM -.->|"Env Injection"| CR
        Job -->|"Cloud Logging JSON +\nReportedErrorEvent"| Obs["Cloud Logging &\nCloud Error Reporting"]
        CR -->|"stdout/stderr JSON"| Obs
    end
```

### Architectural Guarantees

1. **Zero Credential Files for BigQuery**: [src/dyxi_ingest/bigquery_store.py](../src/dyxi_ingest/bigquery_store.py) calls `google.auth.default(scopes=("https://www.googleapis.com/auth/bigquery",))` exclusively. On Cloud Run, short-lived OAuth2 tokens are minted automatically from the metadata server for `dyxi-ingest-sa`. If `GOOGLE_APPLICATION_CREDENTIALS` is accidentally set inside Cloud Run, `prod_bootstrap.py` logs a `WARNING`.
2. **One-Time Deployment Bootstrap**: [scripts/prod_bootstrap.py](../scripts/prod_bootstrap.py) runs **once** via Cloud Run Job `dyxi-ingest-bootstrap` (`--tasks 1 --max-retries 0 --wait`). [Dockerfile](../Dockerfile) launches Uvicorn directly (`exec uvicorn web.main:app ...`) so horizontal scale-outs and cold starts never repeat BigQuery DDL checks.
3. **Single Canonical Data Parser**: `_canonicalize_evaluation_document()` handles both write normalization across all 11 BigQuery tables and joined read reassembly (`GET /read/{user_id}` and `GET /read/{user_id}/{game_id}`), ensuring strict conformance to `{user_challenge, evaluation, resolution, reason}` while handling LLM list/shape variations.
4. **Soft-Deprecation Lifecycle**: `evaluations.is_deprecated` defaults to `FALSE`. All `/read` queries filter `e.is_deprecated = FALSE` unconditionally; `PATCH /deprecate/{user_id}` updates active evaluations for a user to `is_deprecated = TRUE`.
5. **Self-Hosted Swagger UI**: `/docs` serves local Swagger UI v5.36.0 assets (`src/web/static/swagger-ui/`) with `X-Frame-Options: DENY` scoped only to API routes.

---

## 2. Pre-Deployment Checklist

Before running your first deployment, verify:

- [ ] `gcloud` CLI is installed and authenticated (`gcloud auth login`)
- [ ] Target GCP project exists (e.g., `dyxi-502320`) with billing enabled
- [ ] Required GCP APIs are enabled (Section 3)
- [ ] `dyxi-ingest-sa` runtime Service Account and Cloud Build IAM bindings are configured (Section 4)
- [ ] Artifact Registry Docker repo (`dyxi-ingest`) exists in your Cloud Run region (Section 5)
- [ ] GCS bucket exists and contains `<game_name>/` folders with game docs/rubrics (Section 5)
- [ ] All 4 secrets exist in Secret Manager (`gemini-api-key`, `openai-api-key`, `deepseek-api-key`, `dyxi-api-key`) and `dyxi-ingest-sa` has `secretmanager.secretAccessor` (Section 6)

---

## 3. GCP Project & API Enablement

Set deployment variables (example shown with `dyxi-502320` / `europe-west4` / `game_evaluation_stage`; adjust for staging vs. production):

```bash
export PROJECT_ID="dyxi-502320"
export REGION="europe-west4"
export BQ_LOCATION="europe-west4"
export BQ_DATASET_ID="game_evaluation_stage"
export GCS_BUCKET_NAME="${PROJECT_ID}-dyxi-game-docs"
export AR_REPO="dyxi-ingest"
export SERVICE_NAME="dyxi-ingest"
export BOOTSTRAP_JOB_NAME="dyxi-ingest-bootstrap"
export RUNTIME_SA_NAME="dyxi-ingest-sa"
export RUNTIME_SA="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud config set project "${PROJECT_ID}"
```

Enable all required APIs:

```bash
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  bigquery.googleapis.com \
  storage.googleapis.com \
  secretmanager.googleapis.com \
  logging.googleapis.com \
  clouderrorreporting.googleapis.com
```

---

## 4. Service Accounts & Least-Privilege IAM (ADC — Zero Key Files)

### 4.1 Create the Runtime Service Account (`dyxi-ingest-sa`)

Both the one-time bootstrap Cloud Run Job and the autoscaling Cloud Run Service attach this identity—no JSON key files are ever created or mounted:

```bash
gcloud iam service-accounts create "${RUNTIME_SA_NAME}" \
  --display-name="dyxi_ingest Cloud Run Runtime SA"
```

| IAM Role | Scope | Why It Is Needed |
| --- | --- | --- |
| `roles/bigquery.user` | Project | Allows `prod_bootstrap.py` to create the dataset (`CREATE SCHEMA IF NOT EXISTS`) on first deployment and run jobs |
| `roles/bigquery.dataEditor` | Project (or dataset after first deploy) | Allows creating/migrating the 11 tables, inserting evaluation rows, reading via JOINs, and running `UPDATE ... SET is_deprecated = TRUE` |
| `roles/bigquery.jobUser` | Project | Executes BigQuery DDL, parameterized SELECT JOIN, and DML UPDATE jobs |
| `roles/storage.objectViewer` | GCS Bucket | Recursive read-only access to `<game_name>/` game docs & rubrics |
| `roles/secretmanager.secretAccessor` | Per Secret | Runtime env-var injection for the 3 LLM keys and `API_KEY` |

```bash
for ROLE in roles/bigquery.user roles/bigquery.dataEditor roles/bigquery.jobUser; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="${ROLE}"
done
```

### 4.2 Grant Cloud Build Deployment Permissions

Cloud Build builds the image, pushes to Artifact Registry, runs the one-time Cloud Run Job, and deploys the Cloud Run Service:

```bash
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
CLOUDBUILD_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"

for ROLE in roles/artifactregistry.writer roles/run.admin; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${CLOUDBUILD_SA}" \
    --role="${ROLE}"
done

gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA}" \
  --member="serviceAccount:${CLOUDBUILD_SA}" \
  --role="roles/iam.serviceAccountUser"
```

*(If your project executes Cloud Build using the Compute Engine default Service Account, apply the same 3 bindings to `${PROJECT_NUMBER}-compute@developer.gserviceaccount.com`.)*

---

## 5. Artifact Registry & GCS Bucket Setup

### 5.1 Artifact Registry Repository

```bash
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="dyxi_ingest production container images"
```

### 5.2 Google Cloud Storage Bucket & Folder Layout

```bash
gcloud storage buckets create "gs://${GCS_BUCKET_NAME}" \
  --location="${REGION}" \
  --uniform-bucket-level-access \
  --public-access-prevention

gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET_NAME}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/storage.objectViewer"
```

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

- **Supported Formats**: `.pdf`, `.docx`, `.pptx`, `.xlsx`, `.html`, `.csv`, `.asciidoc` (converted whole-document without chunking via **Docling** with `TableFormerMode.ACCURATE` + `do_formula_enrichment=True` to unbroken Markdown), native `.md` (preserved verbatim), `.tsv` (Markdown pipe table), `.json`/`.yaml`/`.xml` (fenced Markdown), and plain text.
- **Folder Merging**: All documents extracted recursively inside `<game_name>/information/` are merged into one Markdown document and fed to `game_info`; all documents extracted recursively inside `<game_name>/evaluation/` are merged into one Markdown document and fed to `game_metric_evaluation`.
- **Blocked Automatically**: Dotfiles (`.env`, `.git*`), secret keys (`.pem`, `.key`), images/audio/archives, files > 10 MiB, and `.docx` zip bombs > 25 MiB uncompressed.

---

## 6. Secret Manager Setup

Store all 4 runtime secrets in Secret Manager:

```bash
# Generate a strong random API key for X-API-Key authentication
python3 -c "import secrets; print(secrets.token_urlsafe(48))" > /tmp/dyxi_api_key.txt

printf '%s' "YOUR_REAL_GEMINI_API_KEY"   | gcloud secrets create gemini-api-key   --data-file=-
printf '%s' "YOUR_REAL_OPENAI_API_KEY"   | gcloud secrets create openai-api-key   --data-file=-
printf '%s' "YOUR_REAL_DEEPSEEK_API_KEY" | gcloud secrets create deepseek-api-key --data-file=-
gcloud secrets create dyxi-api-key --data-file=/tmp/dyxi_api_key.txt
rm -f /tmp/dyxi_api_key.txt

for SECRET in gemini-api-key openai-api-key deepseek-api-key dyxi-api-key; do
  gcloud secrets add-iam-policy-binding "${SECRET}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/secretmanager.secretAccessor"
done
```

### Runtime Configuration Resolution (`.env` → Cloud Run Env Vars + Secret Manager)

[config.py](../config.py) checks whether the root `.env` file exists before loading settings:

1. **Local Development (`.env` exists)**: Loads settings from `.env` (and OS environment variables); Google Cloud Secret Manager is not called.
2. **Cloud Run / Production (`.env` absent, excluded by `.dockerignore`)**:
  - Loads non-secret settings (and any env-mounted secrets) from **Cloud Run environment variables**.
  - Automatically fetches any unset credentials (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `API_KEY`) directly from **Google Cloud Secret Manager** using Cloud Run's attached Service Account identity (`ADC` / `roles/secretmanager.secretAccessor`).
  - Default Secret Manager IDs match the table below and can be overridden via environment variables (supports `secret-id`, `secret-id:version`, or full `projects/.../secrets/.../versions/...` paths):

| Config Field | Cloud Run Env Var | Override Env Var | Default Secret Manager ID |
| --- | --- | --- | --- |
| `gemini_api_key` | `GEMINI_API_KEY` | `SM_SECRET_GEMINI_API_KEY` | `gemini-api-key` |
| `openai_api_key` | `OPENAI_API_KEY` | `SM_SECRET_OPENAI_API_KEY` | `openai-api-key` |
| `deepseek_api_key` | `DEEPSEEK_API_KEY` | `SM_SECRET_DEEPSEEK_API_KEY` | `deepseek-api-key` |
| `api_key` | `API_KEY` | `SM_SECRET_API_KEY` | `dyxi-api-key` |

Project ID resolution order for Secret Manager: `SECRET_MANAGER_PROJECT_ID` → `BQ_PROJECT_ID` → `GCS_PROJECT_ID` → `GOOGLE_CLOUD_PROJECT` → `GCLOUD_PROJECT` → ADC project.

---

## 7. BigQuery Schema & One-Time Bootstrap Flow

During every deployment, Cloud Build executes `dyxi-ingest-bootstrap` (`scripts/prod_bootstrap.py`) **once**:

1. **Authenticates via ADC**: Calls `google.auth.default(scopes=("https://www.googleapis.com/auth/bigquery",))` using `dyxi-ingest-sa`.
2. **Checks BigQuery Dataset & All 11 Tables**: Calls `inspect_bigquery_schema()` to verify `BQ_DATASET_ID`, all 11 tables, and `evaluations.is_deprecated`.
3. **Auto-Provisions If Missing**: If the dataset, any table, or `is_deprecated` is missing, runs [sql/bigquery_create_tables.sql](../sql/bigquery_create_tables.sql) in parent-before-child order and re-verifies readiness.
4. **Validates LLM Keys**: Verifies `GEMINI_API_KEY`, `OPENAI_API_KEY`, and `DEEPSEEK_API_KEY` are present and non-placeholder. On failure, logs a `CRITICAL` Google Cloud Error Reporting `ReportedErrorEvent` to `stderr` and exits `1`, **aborting deployment before the live Cloud Run Service is updated**.

Schema references: [docs/bigquery_erd.md](bigquery_erd.md) | [bigquery_erd.png](../bigquery_erd.png) | [sql/bigquery_create_tables.sql](../sql/bigquery_create_tables.sql).

---

## 8. Deploying with the Deployment Script & Cloud Build

### Option A: Turnkey Windows PowerShell Script (`scripts/deploy_cloud_run.ps1`)

Reads `BQ_PROJECT_ID`, `BQ_DATASET_ID`, `BQ_LOCATION`, and `GCS_BUCKET_NAME` from `.env` (all overridable via CLI flags), submits `cloudbuild.yaml`, waits for the one-time bootstrap Job and Service rollout, and prints the live URL:

```powershell
# Preview the exact gcloud builds submit command without executing
.\scripts\deploy_cloud_run.ps1 -GcsBucketName "dyxi-502320-dyxi-game-docs" -DryRun

# Execute full deployment (Build -> One-Time Bootstrap Job -> Cloud Run Service)
.\scripts\deploy_cloud_run.ps1 -GcsBucketName "dyxi-502320-dyxi-game-docs"

# Production with min-instances=1 to eliminate cold starts
.\scripts\deploy_cloud_run.ps1 `
  -ProjectId "dyxi-502320" `
  -Region "europe-west4" `
  -GcsBucketName "dyxi-502320-dyxi-game-docs" `
  -BqDatasetId "game_evaluation_stage" `
  -BqLocation "europe-west4" `
  -MinInstances 1 `
  -MaxInstances 10
```

### Option B: Direct `gcloud builds submit` (Linux / macOS / Cloud Shell)

```bash
gcloud builds submit \
  --config cloudbuild.yaml \
  --polling-interval=10 \
  --substitutions="_REGION=${REGION},_AR_REPO=${AR_REPO},_SERVICE_NAME=${SERVICE_NAME},_BOOTSTRAP_JOB_NAME=${BOOTSTRAP_JOB_NAME},_GCS_BUCKET_NAME=${GCS_BUCKET_NAME},_BQ_DATASET_ID=${BQ_DATASET_ID},_BQ_LOCATION=${BQ_LOCATION},_MIN_INSTANCES=0,_MAX_INSTANCES=10"
```

### Option C: Continuous Deployment on Git Push

```bash
gcloud builds triggers create github \
  --name="deploy-dyxi-ingest-main" \
  --repo-owner="YOUR_ORG" \
  --repo-name="dyxi_ingest" \
  --branch-pattern="^main$" \
  --build-config="cloudbuild.yaml" \
  --substitutions="_REGION=${REGION},_GCS_BUCKET_NAME=${GCS_BUCKET_NAME},_BQ_DATASET_ID=${BQ_DATASET_ID},_BQ_LOCATION=${BQ_LOCATION}"
```

### Cloud Build Pipeline Stage Summary

| Step | Purpose | Runs On |
| --- | --- | --- |
| `build-image` | Builds [Dockerfile](../Dockerfile) (`:${BUILD_ID}` and `:latest`) | Cloud Build |
| `push-image` | Pushes both tags to Artifact Registry | Cloud Build |
| `deploy-bootstrap-job` | Upserts `dyxi-ingest-bootstrap` (`--tasks 1 --max-retries 0 --task-timeout 300s`) | Cloud Run Jobs |
| `run-bootstrap-once` | Runs `python scripts/prod_bootstrap.py` **once** (`--wait`); blocks rollout on failure | Cloud Run Jobs |
| `deploy-service` | Deploys `dyxi-ingest` (`--execution-environment gen2 --cpu-boost --memory 4Gi --cpu 2 --timeout 300 --concurrency 10`) | Cloud Run Service |

---

## 9. Manual Step-by-Step Deployment (Without Cloud Build YAML)

```bash
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:$(date +%Y%m%d-%H%M%S)"

# 1. Build & push image
gcloud builds submit --polling-interval=10 --tag "${IMAGE}" .

# 2. Deploy & run one-time bootstrap Job (ADC identity, zero key files)
gcloud run jobs deploy "${BOOTSTRAP_JOB_NAME}" \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --service-account "${RUNTIME_SA}" \
  --command python \
  --args scripts/prod_bootstrap.py \
  --tasks 1 \
  --max-retries 0 \
  --task-timeout 300s \
  --memory 1Gi \
  --cpu 1 \
  --set-env-vars "GCS_BUCKET_NAME=${GCS_BUCKET_NAME},GCS_PROJECT_ID=${PROJECT_ID},BQ_PROJECT_ID=${PROJECT_ID},BQ_DATASET_ID=${BQ_DATASET_ID},BQ_LOCATION=${BQ_LOCATION},BQ_ENABLED=true,SECRET_MANAGER_PROJECT_ID=${PROJECT_ID},SECRET_MANAGER_ENABLED=true,REQUIRE_API_KEY=true" \
  --set-secrets "GEMINI_API_KEY=gemini-api-key:latest,OPENAI_API_KEY=openai-api-key:latest,DEEPSEEK_API_KEY=deepseek-api-key:latest,API_KEY=dyxi-api-key:latest"

gcloud run jobs execute "${BOOTSTRAP_JOB_NAME}" --region "${REGION}" --wait

# 3. Deploy Cloud Run Service ONLY after bootstrap succeeds
gcloud run deploy "${SERVICE_NAME}" \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --service-account "${RUNTIME_SA}" \
  --port 8080 \
  --execution-environment gen2 \
  --cpu-boost \
  --memory 4Gi \
  --cpu 2 \
  --timeout 300 \
  --concurrency 10 \
  --min-instances 0 \
  --max-instances 10 \
  --set-env-vars "GCS_BUCKET_NAME=${GCS_BUCKET_NAME},GCS_PROJECT_ID=${PROJECT_ID},GCS_MAX_CONTEXT_CHARS=1000000,DOCLING_DO_TABLE_STRUCTURE=true,DOCLING_TABLE_MODE=accurate,DOCLING_DO_FORMULA_ENRICHMENT=true,BQ_PROJECT_ID=${PROJECT_ID},BQ_DATASET_ID=${BQ_DATASET_ID},BQ_LOCATION=${BQ_LOCATION},BQ_ENABLED=true,SECRET_MANAGER_PROJECT_ID=${PROJECT_ID},SECRET_MANAGER_ENABLED=true,REQUIRE_API_KEY=true" \
  --set-secrets "GEMINI_API_KEY=gemini-api-key:latest,OPENAI_API_KEY=openai-api-key:latest,DEEPSEEK_API_KEY=deepseek-api-key:latest,API_KEY=dyxi-api-key:latest" \
  --no-allow-unauthenticated
```

---

## 10. Local Development with ADC (Zero Key Files)

To test BigQuery and `prod_bootstrap.py` locally using the exact same ADC authentication path as Cloud Run (without downloading Service Account JSON keys):

```powershell
# 1. Authenticate local Application Default Credentials
gcloud auth application-default login
gcloud auth application-default set-quota-project dyxi-502320

# 2. Run the bootstrap check locally against your .env settings
uv run python scripts/prod_bootstrap.py

# 3. Start FastAPI dev server locally (Swagger UI at http://127.0.0.1:8000/docs)
uv run fastapi dev src/web/main.py
```

---

## 11. Cloud Run Scaling, Probes & Security Hardening

| Setting | Configured Default | Rationale |
| --- | --- | --- |
| `--memory` | `4Gi` | Accommodates Docling TableFormer + formula enrichment PyTorch models + full-context document extraction |
| `--cpu` | `2` | Keeps Docling PDF/table/formula inference responsive under load |
| `--timeout` | `300` s | Accommodates full-document Docling conversion + LLM evaluation + fallback retry + BigQuery insert |
| `--concurrency` | `10` | Balances concurrent Docling conversions and async LLM calls within 4Gi memory |
| `--min-instances` | `0` (stage) / `1` (prod) | Set `1` in production to eliminate cold-start import latency |
| `--max-instances` | `10` | Caps peak LLM and BigQuery spend |
| Health & Readiness Probes | `GET /health` & `GET /ready` on `8080` | `/health` is an instant liveness probe; `/ready` verifies config & pre-baked Docling models (`/app/models/docling`) with zero external API calls |
| Execution Env & CPU Boost | `--execution-environment gen2 --cpu-boost` | Full Linux compatibility for PyTorch/Docling plus faster cold-start boot |
| Logging & Trace | Cloud Logging JSON + `X-Cloud-Trace-Context` | Single-line JSON logs with accurate severities and request trace correlation |
| IAM Auth | `--no-allow-unauthenticated` | Requires Cloud Run IAM `roles/run.invoker` + application `X-API-Key` |

### Granting Calling Services IAM Invoker Permission

```bash
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --region "${REGION}" \
  --member="serviceAccount:caller-backend@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/run.invoker"
```

### Setting Production CORS Origins

Use Cloud Run's custom delimiter `^@^` so commas inside JSON arrays do not split env vars:

```bash
gcloud run services update "${SERVICE_NAME}" \
  --region "${REGION}" \
  --update-env-vars '^@^CORS_ORIGINS=["https://app.yourdomain.com"]'
```

> **Multi-Instance Rate Limiting Note**: `SlidingWindowRateLimiter` in [src/web/security.py](../src/web/security.py) is per-instance in memory. For strict global rate limits across multiple Cloud Run instances, front the service with **Cloud Armor** or **API Gateway**.

---

## 12. Post-Deployment Verification Runbook

### 12.1 Check Bootstrap Job Logs (ADC Mode & Schema Readiness)

```bash
gcloud logging read \
  "resource.type=cloud_run_job AND resource.labels.job_name=${BOOTSTRAP_JOB_NAME}" \
  --limit=20 \
  --format="table(timestamp,severity,jsonPayload.auth_mode,jsonPayload.message)"
```

Confirm `auth_mode=application_default_credentials` and `"Production bootstrap checks passed; service is ready for Cloud Run traffic."`

### 12.2 Smoke-Test All Live Endpoints

```bash
SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format='value(status.url)')"
ID_TOKEN="$(gcloud auth print-identity-token)"
API_KEY="$(gcloud secrets versions access latest --secret=dyxi-api-key)"

# 1. Liveness & readiness checks
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/health"
curl -fsS -H "Authorization: Bearer ${ID_TOKEN}" "${SERVICE_URL}/ready"

# 2. Evaluate gameplay (GCS -> LiteLLM -> 11 BigQuery tables via ADC)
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
      "child_gameplay_metric": {"accuracy": 0.82, "avg_response_latency_ms": 2300}
    }
  }'

# 3. Read all active (is_deprecated=FALSE) evaluations for user_id
curl -fsS \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "X-API-Key: ${API_KEY}" \
  "${SERVICE_URL}/read/smoke_user_1"

# 4. Read active evaluations for user_id + game_id
curl -fsS \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "X-API-Key: ${API_KEY}" \
  "${SERVICE_URL}/read/smoke_user_1/phoneme_dash_v1"

# 5. Soft-deprecate all active evaluations for smoke_user_1
curl -fsS -X PATCH \
  -H "Authorization: Bearer ${ID_TOKEN}" \
  -H "X-API-Key: ${API_KEY}" \
  "${SERVICE_URL}/deprecate/smoke_user_1"
```

### 12.3 Verify BigQuery Tables

```bash
bq ls "${PROJECT_ID}:${BQ_DATASET_ID}"
bq show --schema --format=prettyjson "${PROJECT_ID}:${BQ_DATASET_ID}.evaluations"
```

---

## 13. Observability, Rollbacks & Secret Rotation

### Inspect Cloud Logging & Cloud Error Reporting

```bash
gcloud logging read \
  "resource.type=cloud_run_revision AND resource.labels.service_name=${SERVICE_NAME} AND severity>=WARNING" \
  --limit=50
```

Fatal failures in `prod_bootstrap.py` automatically surface in **GCP Console → Error Reporting** under service `dyxi-ingest` tagged with the exact Cloud Run revision.

### Instant Zero-Downtime Rollback

```bash
gcloud run revisions list --service "${SERVICE_NAME}" --region "${REGION}"

gcloud run services update-traffic "${SERVICE_NAME}" \
  --region "${REGION}" \
  --to-revisions="dyxi-ingest-00001-abc=100"
```

### Rotating Secrets

```bash
printf '%s' "NEW_SECRET_VALUE" | gcloud secrets versions add gemini-api-key --data-file=-
gcloud run services update "${SERVICE_NAME}" --region "${REGION}" --update-labels="secret-rotated=$(date +%s)"
```

---

## 14. Troubleshooting Matrix

| Symptom / HTTP Status | Root Cause | Resolution |
| --- | --- | --- |
| `Application Default Credentials (ADC) are not available for BigQuery` | Cloud Run lacks a Service Account, or local dev has no ADC session | Attach `--service-account ${RUNTIME_SA}` on Cloud Run; locally run `gcloud auth application-default login` |
| `WARNING: GOOGLE_APPLICATION_CREDENTIALS is set on Cloud Run` | Static JSON key env var was configured in Cloud Run | Remove `GOOGLE_APPLICATION_CREDENTIALS` from Cloud Run env vars and rely on the attached Service Account identity |
| Bootstrap job exits `1` with `Missing or placeholder required LLM API key(s)` | One of `GEMINI_API_KEY`, `OPENAI_API_KEY`, `DEEPSEEK_API_KEY` is empty or still `your-*` | Update secrets in Secret Manager and confirm `--set-secrets` + `roles/secretmanager.secretAccessor` |
| Bootstrap job fails with `403 ... bigquery.datasets.create` | `dyxi-ingest-sa` lacks `roles/bigquery.user` | Grant `roles/bigquery.user` to `dyxi-ingest-sa` (or pre-create the dataset) |
| `HTTP 503 Authentication is not configured on the server.` | `REQUIRE_API_KEY=true` with empty `API_KEY` | Bind `API_KEY=dyxi-api-key:latest` via `--set-secrets` |
| `HTTP 401 Invalid or missing API key.` | Missing or incorrect `X-API-Key` header | Pass `X-API-Key` matching `dyxi-api-key` |
| `HTTP 404 No readable documentation found for the requested game.` | GCS folder `<GCS_BASE_PREFIX>/<game_name>/` is empty or missing | Upload `.pdf`/`.docx`/`.md`/text docs under `gs://<GCS_BUCKET_NAME>/<game_name>/` |
| `HTTP 502` on `PATCH /deprecate/{user_id}` right after `POST /evaluate` | BigQuery streaming buffer restriction (~30 min after `insert_rows_json`) | Retry once rows flush from BigQuery's streaming buffer |
| `HTTP 429 Rate limit exceeded.` | Exceeded `RATE_LIMIT_REQUESTS` in `RATE_LIMIT_WINDOW_SECONDS` | Respect `Retry-After` or increase limits |
| `HTTP 502 Evaluation model service is currently unavailable.` | Primary (`gemini-3.5-flash-lite`) and both fallbacks (`gpt-6-luna`, `deepseek-v4-flash`) failed or timed out | Inspect Cloud Logging for provider quota/auth errors and ensure `LLM_TIMEOUT` < Cloud Run `--timeout` |

&nbsp;