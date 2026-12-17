<#
.SYNOPSIS
  Deploy CityCare Smart Hospital to Azure (Container Apps + Postgres + Service Bus + Key Vault + monitoring).

.DESCRIPTION
  Creates resources that COST MONEY while they exist. Remove everything afterwards with:
      az group delete --name <ResourceGroup> --yes

  Steps: 1) platform (Bicep, deployApps=false)  2) build images in ACR (az acr build, no local Docker needed)
         3) Container Apps (Bicep, deployApps=true)  4) load the knowledge base into AI Search

  Generated secrets are kept only in .azure-secrets.json (git-ignored) so that re-runs reuse them,
  and in Key Vault. Nothing secret is written into the repository.

.EXAMPLE
  ./scripts/deploy_azure.ps1 -ResourceGroup rg-smarthospital-dev -Location centralindia -AlertEmail you@example.com
#>
param(
    [Parameter(Mandatory = $true)] [string] $ResourceGroup,
    [string] $Location = "centralindia",
    [string] $OpenAiLocation = "",
    [string] $EnvName = "dev",
    [Parameter(Mandatory = $true)] [string] $AlertEmail,
    [bool] $DeployOpenAI = $true,
    [bool] $DeploySearch = $true,
    [bool] $DeployApim = $false,
    [string] $ImageTag = (Get-Date -Format "yyyyMMddHHmm")
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $OpenAiLocation) { $OpenAiLocation = $Location }

function New-Secret([int] $Length = 32) {
    $chars = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    $bytes = New-Object byte[] $Length
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $chars[$_ % $chars.Length] })
}

# ---- secrets (generated once, reused on re-runs)
$SecretFile = Join-Path $Root ".azure-secrets.json"
if (Test-Path $SecretFile) {
    $S = Get-Content $SecretFile -Raw | ConvertFrom-Json
} else {
    $S = [pscustomobject]@{
        postgresPassword    = (New-Secret 24) + "!a1"
        serviceClientSecret = New-Secret 40
        patientRefHmacKey   = New-Secret 40
        seedPassword        = (New-Secret 12) + "!a1"
    }
    $S | ConvertTo-Json | Out-File -Encoding utf8 $SecretFile
    Write-Host "Generated secrets in $SecretFile (git-ignored). The demo users' password is the 'seedPassword' value there."
}

$common = @(
    "envName=$EnvName", "openAiLocation=$OpenAiLocation", "alertEmail=$AlertEmail",
    "deployOpenAI=$($DeployOpenAI.ToString().ToLower())", "deploySearch=$($DeploySearch.ToString().ToLower())",
    "deployApim=$($DeployApim.ToString().ToLower())", "imageTag=$ImageTag",
    "postgresPassword=$($S.postgresPassword)", "serviceClientSecret=$($S.serviceClientSecret)",
    "patientRefHmacKey=$($S.patientRefHmacKey)", "seedPassword=$($S.seedPassword)"
)
$template = Join-Path $Root "infra/bicep/main.bicep"

Write-Host "==> 1/4 Resource group and platform resources"
az group create --name $ResourceGroup --location $Location --tags project=citycare-smart-hospital data=synthetic-only | Out-Null
$out = az deployment group create --resource-group $ResourceGroup --name "platform-$ImageTag" --template-file $template `
    --parameters @common deployApps=false --query properties.outputs -o json | ConvertFrom-Json
$acr = $out.acrName.value

Write-Host "==> 2/4 Building images in $acr (cloud build)"
$images = @(
    @{ name = "identity-service"; file = "services/identity/Dockerfile" },
    @{ name = "patient-service"; file = "services/patient/Dockerfile" },
    @{ name = "doctor-staff-service"; file = "services/doctor_staff/Dockerfile" },
    @{ name = "appointment-service"; file = "services/appointment/Dockerfile" },
    @{ name = "emr-service"; file = "services/emr/Dockerfile" },
    @{ name = "lab-service"; file = "services/lab/Dockerfile" },
    @{ name = "pharmacy-service"; file = "services/pharmacy/Dockerfile" },
    @{ name = "billing-service"; file = "services/billing/Dockerfile" },
    @{ name = "bed-ward-service"; file = "services/bed_ward/Dockerfile" },
    @{ name = "notification-service"; file = "services/notification/Dockerfile" },
    @{ name = "agents"; file = "agents/Dockerfile" },
    @{ name = "gateway"; file = "gateway/Dockerfile" }
)
foreach ($img in $images) {
    Write-Host "    building smarthospital/$($img.name):$ImageTag"
    az acr build --registry $acr --image "smarthospital/$($img.name):$ImageTag" --file $img.file $Root --no-logs | Out-Null
}

Write-Host "==> 3/4 Container Apps"
$out = az deployment group create --resource-group $ResourceGroup --name "apps-$ImageTag" --template-file $template `
    --parameters @common deployApps=true --query properties.outputs -o json | ConvertFrom-Json

if ($DeploySearch -and $out.searchName.value) {
    Write-Host "==> 4/4 Loading knowledge base into AI Search"
    python (Join-Path $Root "scripts/ingest_kb.py") --service $out.searchName.value --resource-group $ResourceGroup
}

Write-Host ""
Write-Host "Web UI and API : $($out.gatewayUrl.value)"
Write-Host "App Insights   : $($out.appInsightsName.value)   (import monitoring/workbooks/*.json as workbooks)"
Write-Host "Run scenarios  : python tests/e2e/run_scenarios.py --base $($out.gatewayUrl.value)"
Write-Host "Delete all     : az group delete --name $ResourceGroup --yes"
