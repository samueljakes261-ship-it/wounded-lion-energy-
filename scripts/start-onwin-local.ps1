# Onwin live and prematch odds are collected in the Chrome window on this PC.
# Odds are sent outbound to the VPS. The VPS Chrome collector is not the feed.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = "python"
}

Write-Host "Onwin local collector (live and prematch)"
Write-Host "Repo: $Root"
& $Python -m parsers.onwin.local_collector
exit $LASTEXITCODE
