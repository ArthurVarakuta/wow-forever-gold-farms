# Refresh WoW Forever gold-farm prices + rebuild dashboard & Excel.
# Run at most about once per hour (Blizzard publishes AH data hourly).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

Write-Host '== Fetching EU RP (set D) prices from Umbral Market ==' -ForegroundColor Cyan
python scripts\fetch_prices.py
if ($LASTEXITCODE -ne 0) { throw 'fetch_prices.py failed' }

Write-Host '== Building dataset, dashboard.html and Excel ==' -ForegroundColor Cyan
python scripts\build.py
if ($LASTEXITCODE -ne 0) { throw 'build.py failed' }

Write-Host ''
Write-Host 'Done. Open dashboard.html (live prices) or WoW_Forever_Gold_Farms.xlsx (snapshot).' -ForegroundColor Green