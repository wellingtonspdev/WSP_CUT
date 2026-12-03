param(
    [string]$SourceRoot = "",
    [switch]$CopyInsteadOfLink
)

$ErrorActionPreference = "Stop"
if (-not $SourceRoot) {
    $SourceRoot = Split-Path -Parent $PSScriptRoot
}
$SourceData = Join-Path $SourceRoot "data"
$SourceEnv = Join-Path $SourceRoot ".env"
$TargetRoot = Join-Path $env:LOCALAPPDATA "ViceCutData"

if (-not (Test-Path $SourceData)) {
    throw "Pasta de dados de origem nao encontrada: $SourceData"
}
New-Item -ItemType Directory -Force -Path $TargetRoot | Out-Null

# Remove empty temporary db created during a prior clean test if not already configured
$tmpDb = Join-Path $TargetRoot "peakcut.db"
if (-not $CopyInsteadOfLink) {
    $storageFile = Join-Path $TargetRoot "storage.json"
    $payload = @{ path = (Resolve-Path $SourceData).Path } | ConvertTo-Json
    [System.IO.File]::WriteAllText($storageFile, $payload, [System.Text.UTF8Encoding]::new($false))
    Write-Host ("Vinculado storage.json -> {0}" -f (Resolve-Path $SourceData).Path) -ForegroundColor Green
} else {
    Write-Host ("Copiando dados de {0} para {1}..." -f $SourceData, $TargetRoot) -ForegroundColor Cyan
    Copy-Item -Path (Join-Path $SourceData "*") -Destination $TargetRoot -Recurse -Force
    $storageFile = Join-Path $TargetRoot "storage.json"
    if (Test-Path $storageFile) { Remove-Item -Force $storageFile }
}

if (Test-Path $SourceEnv) {
    $lines = Get-Content -Path $SourceEnv -Encoding UTF8 | Where-Object {
        $_ -notmatch '^\s*PEAKCUT_DATA\s*=' -and
        $_ -notmatch '^\s*PEAKCUT_VOICE_ENABLED\s*=' -and
        $_ -notmatch '^\s*PEAKCUT_PUBLIC_URL\s*='
    }
    $lines += "PEAKCUT_VOICE_ENABLED=0"
    $targetEnv = Join-Path $TargetRoot ".env"
    [System.IO.File]::WriteAllLines($targetEnv, $lines, [System.Text.UTF8Encoding]::new($false))
    Write-Host ("Importado .env (fallback de chaves/porta) -> {0}" -f $targetEnv) -ForegroundColor Green
}

Write-Host "Configuracoes locais importadas para o ViceCut instalado sem alterar a build/instalador." -ForegroundColor Green
