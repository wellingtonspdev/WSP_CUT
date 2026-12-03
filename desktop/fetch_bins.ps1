param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) {
    $OutDir = Join-Path $PSScriptRoot "vendor\bin"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

function Resolve-RealBinary {
    param(
        [string]$Name,
        [string[]]$ExtraPaths
    )
    $candidates = @()
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { $candidates += $cmd.Source }
    if ($ExtraPaths) { $candidates += $ExtraPaths }

    foreach ($c in $candidates) {
        if (-not $c -or -not (Test-Path $c)) { continue }
        $item = Get-Item $c
        if ($item.LinkType -and $item.Target) {
            $t = if ($item.Target -is [array]) { $item.Target[0] } else { $item.Target }
            if (Test-Path $t) { return (Resolve-Path $t).Path }
        }
        if ($item.Length -gt 500000) {
            return $item.FullName
        }
    }
    return $null
}

$wingetPkgs = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
$ffmpegExtra = @()
$ffprobeExtra = @()
if (Test-Path $wingetPkgs) {
    Get-ChildItem $wingetPkgs -Filter "*FFmpeg*" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $ffmpegExtra += (Get-ChildItem $_.FullName -Filter "ffmpeg.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
        $ffprobeExtra += (Get-ChildItem $_.FullName -Filter "ffprobe.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
    }
}

$ffmpeg = Resolve-RealBinary -Name "ffmpeg.exe" -ExtraPaths $ffmpegExtra
$ffprobe = Resolve-RealBinary -Name "ffprobe.exe" -ExtraPaths $ffprobeExtra
$cfExtra = @(
    (Join-Path $env:USERPROFILE ".gemini\antigravity\bin\cloudflared.exe"),
    (Join-Path $env:ProgramFiles "cloudflared\cloudflared.exe")
)
$cloudflared = Resolve-RealBinary -Name "cloudflared.exe" -ExtraPaths $cfExtra

if (-not $ffmpeg -or -not $ffprobe) {
    throw "ffmpeg.exe ou ffprobe.exe nao encontrados. Instale com: winget install Gyan.FFmpeg"
}

Copy-Item -Force $ffmpeg (Join-Path $OutDir "ffmpeg.exe")
Copy-Item -Force $ffprobe (Join-Path $OutDir "ffprobe.exe")
Write-Host ("Copied ffmpeg.exe ({0:N1} MB)" -f ((Get-Item (Join-Path $OutDir "ffmpeg.exe")).Length / 1MB))
Write-Host ("Copied ffprobe.exe ({0:N1} MB)" -f ((Get-Item (Join-Path $OutDir "ffprobe.exe")).Length / 1MB))

if ($cloudflared) {
    Copy-Item -Force $cloudflared (Join-Path $OutDir "cloudflared.exe")
    Write-Host ("Copied cloudflared.exe ({0:N1} MB)" -f ((Get-Item (Join-Path $OutDir "cloudflared.exe")).Length / 1MB))
} else {
    Write-Warning "cloudflared.exe nao encontrado; o app funcionara localmente mas o tunel QR remoto ficara opcional."
}
