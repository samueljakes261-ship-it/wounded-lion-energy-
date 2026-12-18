# Betfair football odds collected on this PC and posted to the VPS.
# Set the same BETFAIR_EXCHANGE_INGEST_TOKEN on this PC and on the VPS.
# Set BETFAIR_EXCHANGE_PROXY only when this PC cannot open Betfair directly.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $Python = "python"
}

Write-Host "Betfair local collector"
Write-Host "Repo: $Root"
& $Python -m parsers.betfair_exchange.local_collector
exit $LASTEXITCODE
