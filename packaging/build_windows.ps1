<#
.SYNOPSIS
    Build portable Windows desktop package for MediaPull (dist\MediaPull\MediaPull.exe & ZIP).
#>
param(
    [switch]$ForceFetch,
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = "python"
}

Write-Host "=== MediaPull Windows Desktop Build ===" -ForegroundColor Cyan

Write-Host "[1/4] Generating app icons..." -ForegroundColor Yellow
& $Python packaging\generate_icons.py
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed" }

Write-Host "[2/4] Staging yt-dlp, ffmpeg, ffprobe binaries..." -ForegroundColor Yellow
$fetchArgs = @("packaging\fetch_binaries.py")
if ($ForceFetch) { $fetchArgs += "--force" }
& $Python @fetchArgs
if ($LASTEXITCODE -ne 0) { throw "Binary staging failed" }

Write-Host "[3/4] Running PyInstaller..." -ForegroundColor Yellow
if (Test-Path "build\mediapull") { Remove-Item -Recurse -Force "build\mediapull" }
if (Test-Path "dist\MediaPull") { Remove-Item -Recurse -Force "dist\MediaPull" }
& $Python -m PyInstaller --noconfirm --clean packaging\mediapull.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$ExePath = Join-Path $Root "dist\MediaPull\MediaPull.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected executable not found: $ExePath"
}

Write-Host "[4/4] Running smoke test..." -ForegroundColor Yellow
$smokeOut = & $ExePath --smoke-test 2>&1 | Out-String
$smokeExit = $LASTEXITCODE
Write-Host $smokeOut.Trim()
if ($smokeExit -ne 0) {
    throw "Smoke test failed with exit code $smokeExit"
}

if (-not $SkipZip) {
    $ZipPath = Join-Path $Root "dist\MediaPull-Windows-x64.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Write-Host "Creating portable archive: $ZipPath" -ForegroundColor Yellow
    Compress-Archive -Path (Join-Path $Root "dist\MediaPull") -DestinationPath $ZipPath -CompressionLevel Optimal
    Write-Host "Done: $ZipPath" -ForegroundColor Green
} else {
    Write-Host "Done: $ExePath" -ForegroundColor Green
}
