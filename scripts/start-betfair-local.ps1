# Betfair football odds collected in the Kolay90 Chrome and posted to the VPS.
# Chrome on 127.0.0.1:9222 is started when it is not already open.
# Set the same BETFAIR_EXCHANGE_INGEST_TOKEN on this PC and on the VPS.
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
