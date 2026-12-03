param(
    [switch]$SkipBins,
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$DesktopDir = $PSScriptRoot
$RootDir = Split-Path -Parent $DesktopDir
$Python = Join-Path $RootDir ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = (Get-Command python).Source
}

Write-Host "=== 1/4 Verificando binarios embutidos (ffmpeg, ffprobe, cloudflared) ===" -ForegroundColor Cyan
if (-not $SkipBins) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $DesktopDir "fetch_bins.ps1")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

Write-Host "=== 2/4 Empacotando ViceCut.exe via PyInstaller (onedir) ===" -ForegroundColor Cyan
$BuildDir = Join-Path $DesktopDir "build"
$DistDir = Join-Path $DesktopDir "dist"
& $Python -m PyInstaller --noconfirm --clean --workpath $BuildDir --distpath $DistDir (Join-Path $DesktopDir "vicecut.spec")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$ExePath = Join-Path $DistDir "ViceCut\ViceCut.exe"
if (-not (Test-Path $ExePath)) {
    throw "ViceCut.exe nao foi gerado em $ExePath"
}
Write-Host ("ViceCut.exe gerado: {0}" -f $ExePath) -ForegroundColor Green

if ($SkipInstaller) {
    Write-Host "Build concluido sem instalador (-SkipInstaller)." -ForegroundColor Yellow
    exit 0
}

Write-Host "=== 3/4 Localizando Inno Setup (ISCC.exe) ===" -ForegroundColor Cyan
$isccCandidates = @(
    (Get-Command iscc -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $isccCandidates | Select-Object -First 1
if (-not $Iscc) {
    throw "ISCC.exe (Inno Setup 6) nao encontrado. Instale com: winget install -e --id JRSoftware.InnoSetup"
}
Write-Host ("Usando ISCC: {0}" -f $Iscc)

Write-Host "=== 4/4 Compilando ViceCut-Setup-1.0.0.exe ===" -ForegroundColor Cyan
& $Iscc (Join-Path $DesktopDir "installer.iss")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$SetupExe = Join-Path $DistDir "ViceCut-Setup-1.0.0.exe"
if (-not (Test-Path $SetupExe)) {
    throw "Instalador nao encontrado em $SetupExe"
}
$Info = Get-Item $SetupExe
$Hash = (Get-FileHash -Algorithm SHA256 $SetupExe).Hash
Write-Host ""
Write-Host "=== BUILD CONCLUIDO COM SUCESSO ===" -ForegroundColor Green
Write-Host ("Instalador: {0}" -f $SetupExe)
Write-Host ("Tamanho:    {0:N1} MB" -f ($Info.Length / 1MB))
Write-Host ("SHA-256:    {0}" -f $Hash)
