<#
.SYNOPSIS
    Deploys dyxi_ingest to Google Cloud Run via Cloud Build with one-time bootstrap.

.DESCRIPTION
    Reads non-secret GCP & relational database target defaults from the root `.env`
    file (all overridable via CLI flags) and submits `cloudbuild.yaml` which:
      1. Builds and pushes the production image to Artifact Registry.
      2. Runs `scripts/prod_bootstrap.py` ONCE via a Cloud Run Job to verify/create
         all 11 PostgreSQL or MySQL tables and validate LLM keys from Secret Manager.
      3. Deploys the autoscaling Cloud Run Service ONLY if bootstrap succeeds.

.EXAMPLE
    .\scripts\deploy_cloud_run.ps1 -DryRun

.EXAMPLE
    .\scripts\deploy_cloud_run.ps1 -DbDialect "postgresql" -CloudSqlInstance "dyxi-502320:europe-west4:dyxi-pg"
#>

[CmdletBinding()]
param(
    [string]$ProjectId = "",
    [string]$Region = "europe-west4",
    [string]$ArRepo = "dyxi-ingest",
    [string]$ServiceName = "dyxi-ingest",
    [string]$BootstrapJobName = "dyxi-ingest-bootstrap",
    [string]$RuntimeSaName = "dyxi-ingest-sa",
    [string]$GcsBucketName = "",
    [string]$GcsBasePrefix = "",
    [ValidateSet("", "postgresql", "mysql")]
    [string]$DbDialect = "",
    [string]$DbHost = "",
    [string]$DbPort = "",
    [string]$DbName = "",
    [string]$DbUser = "",
    [string]$DbSslMode = "",
    [string]$CloudSqlInstance = "",
    [int]$MinInstances = 0,
    [int]$MaxInstances = 10,
    [int]$PollingInterval = 10,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $RepoRoot ".env"

$EnvMap = @{}
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content $EnvFile) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -gt 0) {
            $k = $trimmed.Substring(0, $idx).Trim()
            $v = $trimmed.Substring($idx + 1).Trim().Trim('"').Trim("'")
            $EnvMap[$k] = $v
        }
    }
}

if (-not $ProjectId)        { $ProjectId        = $EnvMap["GCS_PROJECT_ID"] }
if (-not $GcsBucketName)    { $GcsBucketName    = $EnvMap["GCS_BUCKET_NAME"] }
if (-not $GcsBasePrefix)    { $GcsBasePrefix    = $EnvMap["GCS_BASE_PREFIX"] }
if (-not $DbDialect)        { $DbDialect        = if ($EnvMap["DB_DIALECT"]) { $EnvMap["DB_DIALECT"] } else { "postgresql" } }
if (-not $DbHost)           { $DbHost           = $EnvMap["DB_HOST"] }
if (-not $DbPort)           { $DbPort           = $EnvMap["DB_PORT"] }
if (-not $DbName)           { $DbName           = if ($EnvMap["DB_NAME"]) { $EnvMap["DB_NAME"] } else { "game_evaluation_stage" } }
if (-not $DbUser)           { $DbUser           = if ($EnvMap["DB_USER"]) { $EnvMap["DB_USER"] } else { "postgres" } }
if (-not $DbSslMode)        { $DbSslMode        = $EnvMap["DB_SSL_MODE"] }
if (-not $CloudSqlInstance) { $CloudSqlInstance = $EnvMap["DB_INSTANCE_CONNECTION_NAME"] }

if (-not $ProjectId) {
    throw "ProjectId is required. Pass -ProjectId or set GCS_PROJECT_ID in .env."
}
if (-not $GcsBucketName) {
    throw "GcsBucketName is required. Pass -GcsBucketName or set GCS_BUCKET_NAME in .env."
}

$RuntimeSa = "$RuntimeSaName@$ProjectId.iam.gserviceaccount.com"
$Substitutions = @(
    "_REGION=$Region",
    "_AR_REPO=$ArRepo",
    "_SERVICE_NAME=$ServiceName",
    "_BOOTSTRAP_JOB_NAME=$BootstrapJobName",
    "_RUNTIME_SA=$RuntimeSa",
    "_GCS_BUCKET_NAME=$GcsBucketName",
    "_GCS_BASE_PREFIX=$GcsBasePrefix",
    "_DB_DIALECT=$DbDialect",
    "_DB_HOST=$DbHost",
    "_DB_PORT=$DbPort",
    "_DB_NAME=$DbName",
    "_DB_USER=$DbUser",
    "_DB_SSL_MODE=$DbSslMode",
    "_CLOUD_SQL_INSTANCE=$CloudSqlInstance",
    "_MIN_INSTANCES=$MinInstances",
    "_MAX_INSTANCES=$MaxInstances"
) -join ","

Write-Host "=== dyxi_ingest Google Cloud Run Deployment ===" -ForegroundColor Cyan
Write-Host "  Project ID       : $ProjectId"
Write-Host "  Region           : $Region"
Write-Host "  Runtime SA (ADC) : $RuntimeSa"
Write-Host "  GCS Bucket       : $GcsBucketName (prefix: '$GcsBasePrefix')"
Write-Host "  Database         : $DbDialect / $DbName (Cloud SQL: '$CloudSqlInstance', Host: '$DbHost')"
Write-Host "  Bootstrap Job    : $BootstrapJobName (runs ONCE per deploy)"
Write-Host "  Cloud Run Service: $ServiceName (min=$MinInstances, max=$MaxInstances)"
Write-Host "  Polling Interval : ${PollingInterval}s (avoids Cloud Build 60 req/min quota)"
Write-Host ""

$GcloudArgs = @(
    "builds", "submit",
    "--project", $ProjectId,
    "--config", (Join-Path $RepoRoot "cloudbuild.yaml"),
    "--polling-interval=$PollingInterval",
    "--substitutions", $Substitutions,
    $RepoRoot
)

if ($DryRun) {
    Write-Host "[DRY RUN] Would execute:" -ForegroundColor Yellow
    Write-Host ("gcloud " + ($GcloudArgs -join " "))
    exit 0
}

if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
    throw "gcloud CLI is not installed or not on PATH. Install Google Cloud SDK first."
}

$ErrorActionPreference = "Continue"
& gcloud @GcloudArgs
$BuildExitCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($BuildExitCode -ne 0) {
    throw "Cloud Build deployment failed with exit code $BuildExitCode."
}

$ErrorActionPreference = "Continue"
$ServiceUrl = (& gcloud run services describe $ServiceName --project $ProjectId --region $Region --format "value(status.url)")
$ErrorActionPreference = "Stop"
Write-Host ""
Write-Host "Deployment succeeded! Live Cloud Run URL: $ServiceUrl" -ForegroundColor Green
