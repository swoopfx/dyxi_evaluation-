<#
.SYNOPSIS
    Syncs `.env` configuration and secrets to Google Cloud Secret Manager and Cloud Run.

.DESCRIPTION
    Reads the project root `.env` file without printing secret values:
      1. Creates/updates the 4 Secret Manager secrets (`gemini-api-key`,
         `openai-api-key`, `deepseek-api-key`, `dyxi-api-key`) using raw UTF-8
         bytes (no BOM, no trailing newline).
      2. Grants `roles/secretmanager.secretAccessor` on those secrets to the
         Service Account attached to your Cloud Run service.
      3. Runs `gcloud run services update` (and optionally `gcloud run jobs update`)
         to apply all non-secret `.env` variables via `--update-env-vars` (skipping
         Cloud Run-reserved `PORT` and container-managed `HOST`,
         `GCS_CREDENTIALS_PATH`, `DOCLING_ARTIFACTS_PATH`) and binds all 4 secrets
         via `--update-secrets`.

.EXAMPLE
    .\scripts\sync_env_to_cloud_run.ps1 -DryRun

.EXAMPLE
    .\scripts\sync_env_to_cloud_run.ps1 -ServiceName "dyxi-ingest" -Region "europe-west4"
#>

[CmdletBinding()]
param(
    [string]$ProjectId = "",
    [string]$Region = "",
    [string]$ServiceName = "dyxi-ingest",
    [string]$BootstrapJobName = "dyxi-ingest-bootstrap",
    [string]$RuntimeSa = "",
    [switch]$SecretsOnly,
    [switch]$UpdateBootstrapJob,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# Helpers to run `gcloud` cleanly under Windows PowerShell 5.1:
# `gcloud` writes normal progress messages to stderr, which PowerShell 5.1 treats
# as terminating NativeCommandErrors whenever `$ErrorActionPreference = "Stop"`.
function Invoke-GcloudProbe {
    param([string[]]$Arguments)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & gcloud @Arguments 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prev
    }
    return [pscustomobject]@{
        ExitCode = $code
        Output   = ($output | Out-String).Trim()
    }
}

function Invoke-GcloudChecked {
    param(
        [string[]]$Arguments,
        [string]$ErrorMessage = "gcloud command failed."
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & gcloud @Arguments
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prev
    }
    if ($code -ne 0) {
        throw "$ErrorMessage (exit code $code)"
    }
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $RepoRoot ".env"

if (-not (Test-Path $EnvFile)) {
    throw "Root .env file not found at: $EnvFile"
}

# Parse KEY=VALUE pairs from `.env` (preserving insertion order).
$EnvMap = [ordered]@{}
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

if (-not $ProjectId) {
    $ProjectId = if ($EnvMap["BQ_PROJECT_ID"]) { $EnvMap["BQ_PROJECT_ID"] } else { $EnvMap["GCS_PROJECT_ID"] }
}
if (-not $Region) {
    $Region = if ($EnvMap["BQ_LOCATION"]) { $EnvMap["BQ_LOCATION"] } else { "europe-west4" }
}
if (-not $ProjectId) {
    throw "ProjectId is required. Pass -ProjectId or set BQ_PROJECT_ID in .env."
}

# Map `.env` secret keys -> Google Cloud Secret Manager IDs (matches config.py & cloudbuild.yaml).
$SecretKeyMap = [ordered]@{
    "GEMINI_API_KEY"   = "gemini-api-key"
    "OPENAI_API_KEY"   = "openai-api-key"
    "DEEPSEEK_API_KEY" = "deepseek-api-key"
    "API_KEY"          = "dyxi-api-key"
}

# Variables that must NOT be overwritten via Cloud Run `--update-env-vars`:
#   - PORT: reserved and injected automatically by Cloud Run
#   - HOST: container binds 0.0.0.0 inside Dockerfile
#   - GCS_CREDENTIALS_PATH: Cloud Run uses built-in Service Account (ADC)
#   - DOCLING_ARTIFACTS_PATH: Dockerfile pre-bakes models to /app/models/docling
$ExcludedEnvVars = @(
    "PORT",
    "HOST",
    "GCS_CREDENTIALS_PATH",
    "DOCLING_ARTIFACTS_PATH"
) + $SecretKeyMap.Keys

$EnvPairs = [System.Collections.Generic.List[string]]::new()
foreach ($key in $EnvMap.Keys) {
    if ($ExcludedEnvVars -contains $key) { continue }
    $EnvPairs.Add("$key=$($EnvMap[$key])")
}
$EnvPairs.Add("SECRET_MANAGER_PROJECT_ID=$ProjectId")
$EnvPairs.Add("SECRET_MANAGER_ENABLED=true")

$EnvVarsArg = $EnvPairs -join ","

$SecretBindings = [System.Collections.Generic.List[string]]::new()
foreach ($entry in $SecretKeyMap.GetEnumerator()) {
    if ($EnvMap[$entry.Key]) {
        $SecretBindings.Add("$($entry.Key)=$($entry.Value):latest")
    }
}
$SecretsArg = $SecretBindings -join ","

$ServiceExists = $false
if (-not $DryRun) {
    if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
        throw "gcloud CLI is not installed or not on PATH."
    }
    $SvcProbe = Invoke-GcloudProbe -Arguments @(
        "run", "services", "describe", $ServiceName,
        "--project", $ProjectId,
        "--region", $Region,
        "--format", "value(spec.template.spec.serviceAccountName)"
    )
    if ($SvcProbe.ExitCode -eq 0) {
        $ServiceExists = $true
        if (-not $RuntimeSa -and $SvcProbe.Output) {
            $RuntimeSa = $SvcProbe.Output
        }
    }
}
if (-not $RuntimeSa) {
    $RuntimeSa = "dyxi-ingest-sa@$ProjectId.iam.gserviceaccount.com"
}

Write-Host "=== Syncing .env -> Google Cloud Secret Manager & Cloud Run ===" -ForegroundColor Cyan
Write-Host "  Project ID       : $ProjectId"
Write-Host "  Region           : $Region"
Write-Host "  Cloud Run Service: $ServiceName"
Write-Host "  Runtime SA       : $RuntimeSa"
Write-Host "  Secrets to sync  : $($SecretBindings.Count)"
Write-Host "  Env vars to sync : $($EnvPairs.Count)"
Write-Host ""

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# Step 0: Ensure the runtime Service Account exists (auto-create if missing in this project).
if (-not $DryRun) {
    $SaProbe = Invoke-GcloudProbe -Arguments @(
        "iam", "service-accounts", "describe", $RuntimeSa,
        "--project", $ProjectId
    )
    if ($SaProbe.ExitCode -ne 0) {
        if ($RuntimeSa -like "*@$ProjectId.iam.gserviceaccount.com") {
            $SaAccountId = $RuntimeSa.Split("@")[0]
            Write-Host "Service account '$RuntimeSa' does not exist; creating it..." -ForegroundColor Cyan
            Invoke-GcloudChecked -Arguments @(
                "iam", "service-accounts", "create", $SaAccountId,
                "--project", $ProjectId,
                "--display-name=dyxi-ingest Cloud Run Runtime SA"
            ) -ErrorMessage "Failed creating service account '$RuntimeSa'"

            # Wait briefly for GCP IAM eventual consistency before binding policies.
            Write-Host "Waiting 5s for GCP IAM propagation..."
            Start-Sleep -Seconds 5

            # Grant baseline BigQuery ADC roles on the project.
            foreach ($role in @("roles/bigquery.user", "roles/bigquery.dataEditor", "roles/bigquery.jobUser")) {
                Invoke-GcloudChecked -Arguments @(
                    "projects", "add-iam-policy-binding", $ProjectId,
                    "--member=serviceAccount:$RuntimeSa",
                    "--role=$role",
                    "--quiet"
                ) -ErrorMessage "Failed granting $role to $RuntimeSa"
            }

            # Grant read-only GCS bucket access if GCS_BUCKET_NAME is configured.
            $GcsBucket = $EnvMap["GCS_BUCKET_NAME"]
            if ($GcsBucket) {
                $BucketProbe = Invoke-GcloudProbe -Arguments @(
                    "storage", "buckets", "add-iam-policy-binding", "gs://$GcsBucket",
                    "--member=serviceAccount:$RuntimeSa",
                    "--role=roles/storage.objectViewer",
                    "--quiet"
                )
                if ($BucketProbe.ExitCode -ne 0) {
                    Write-Warning "Could not grant roles/storage.objectViewer on gs://$GcsBucket (bucket may not exist yet)."
                }
            }
        }
        else {
            throw "Service account '$RuntimeSa' does not exist. Pass an existing -RuntimeSa or create it first."
        }
    }
}

# Step 1 & 2: Upsert each populated secret in Secret Manager and grant IAM access.
foreach ($entry in $SecretKeyMap.GetEnumerator()) {
    $envKey = $entry.Key
    $secretId = $entry.Value
    $secretVal = $EnvMap[$envKey]

    if (-not $secretVal) {
        Write-Warning "Skipping $envKey ($secretId): empty in .env"
        continue
    }

    if ($DryRun) {
        Write-Host "[DRY RUN] Upsert secret '$secretId' from .env[$envKey] and grant secretAccessor to $RuntimeSa" -ForegroundColor Yellow
        continue
    }

    # Create secret container if it does not yet exist.
    $SecretProbe = Invoke-GcloudProbe -Arguments @("secrets", "describe", $secretId, "--project", $ProjectId)
    if ($SecretProbe.ExitCode -ne 0) {
        Write-Host "Creating Secret Manager secret '$secretId'..."
        Invoke-GcloudChecked -Arguments @("secrets", "create", $secretId, "--project", $ProjectId, "--replication-policy=automatic") -ErrorMessage "Failed creating secret '$secretId'"
    }

    # Write raw UTF-8 bytes without BOM or trailing newline to a temp file and upload.
    $tmpFile = [System.IO.Path]::GetTempFileName()
    try {
        [System.IO.File]::WriteAllText($tmpFile, $secretVal, $Utf8NoBom)
        Write-Host "Adding new version to secret '$secretId'..."
        Invoke-GcloudChecked -Arguments @("secrets", "versions", "add", $secretId, "--project", $ProjectId, "--data-file=$tmpFile") -ErrorMessage "Failed adding version to secret '$secretId'"
    }
    finally {
        if (Test-Path $tmpFile) { Remove-Item -Force $tmpFile }
    }

    # Grant the Cloud Run runtime service account read access to this secret (retry briefly for IAM propagation).
    $Bound = $false
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $IamProbe = Invoke-GcloudProbe -Arguments @(
            "secrets", "add-iam-policy-binding", $secretId,
            "--project", $ProjectId,
            "--member=serviceAccount:$RuntimeSa",
            "--role=roles/secretmanager.secretAccessor",
            "--quiet"
        )
        if ($IamProbe.ExitCode -eq 0) {
            $Bound = $true
            break
        }
        if ($attempt -lt 3) {
            Start-Sleep -Seconds 3
        }
        else {
            throw "Failed granting secretAccessor on '$secretId' to $RuntimeSa`: $($IamProbe.Output)"
        }
    }
}

# Step 3: Update the Cloud Run Service with non-secret env vars + Secret Manager bindings.
$ServiceUpdateArgs = @(
    "run", "services", "update", $ServiceName,
    "--project", $ProjectId,
    "--region", $Region,
    "--update-env-vars", $EnvVarsArg
)
if ($SecretsArg) {
    $ServiceUpdateArgs += @("--update-secrets", $SecretsArg)
}

if ($SecretsOnly) {
    Write-Host ""
    Write-Host "Secrets synced to Secret Manager (-SecretsOnly specified; skipped Cloud Run service update)." -ForegroundColor Green
    exit 0
}

if ($DryRun) {
    Write-Host ""
    Write-Host "[DRY RUN] Would execute:" -ForegroundColor Yellow
    Write-Host ("gcloud " + ($ServiceUpdateArgs -join " "))
}
elseif (-not $ServiceExists) {
    Write-Host ""
    Write-Warning "Cloud Run service '$ServiceName' was not found in region '$Region' (project '$ProjectId')."
    Write-Host "All Secret Manager secrets have been synced for '$RuntimeSa'." -ForegroundColor Green

    $ListProbe = Invoke-GcloudProbe -Arguments @("run", "services", "list", "--project", $ProjectId, "--format", "table(metadata.name,region)")
    if ($ListProbe.ExitCode -eq 0 -and $ListProbe.Output) {
        Write-Host ""
        Write-Host "Existing Cloud Run services in project '$ProjectId':" -ForegroundColor Cyan
        Write-Host $ListProbe.Output
        Write-Host ""
        Write-Host "Re-run with the matching service name/region, e.g.:" -ForegroundColor Yellow
        Write-Host "  .\scripts\sync_env_to_cloud_run.ps1 -ServiceName '<name>' -Region '<region>'" -ForegroundColor Yellow
    }
    else {
        Write-Host "Deploy the service first with: .\scripts\deploy_cloud_run.ps1" -ForegroundColor Yellow
    }
}
else {
    Write-Host ""
    Write-Host "Updating Cloud Run service '$ServiceName'..." -ForegroundColor Cyan
    Invoke-GcloudChecked -Arguments $ServiceUpdateArgs -ErrorMessage "gcloud run services update failed"
}

# Optional Step 4: Keep the one-time bootstrap Cloud Run Job in sync too.
if ($UpdateBootstrapJob) {
    $JobUpdateArgs = @(
        "run", "jobs", "update", $BootstrapJobName,
        "--project", $ProjectId,
        "--region", $Region,
        "--update-env-vars", $EnvVarsArg
    )
    if ($SecretsArg) {
        $JobUpdateArgs += @("--update-secrets", $SecretsArg)
    }

    if ($DryRun) {
        Write-Host "[DRY RUN] Would execute:" -ForegroundColor Yellow
        Write-Host ("gcloud " + ($JobUpdateArgs -join " "))
    }
    else {
        Write-Host "Updating Cloud Run Job '$BootstrapJobName'..." -ForegroundColor Cyan
        Invoke-GcloudChecked -Arguments $JobUpdateArgs -ErrorMessage "gcloud run jobs update failed"
    }
}

if (-not $DryRun -and $ServiceExists) {
    Write-Host ""
    Write-Host "Cloud Run configuration and secrets synced successfully!" -ForegroundColor Green
}
