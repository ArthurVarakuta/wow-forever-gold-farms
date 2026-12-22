# deploy.ps1 — assemble a clean static site and deploy it to Cloudflare Pages.
#
# Usage:
#   .\scripts\deploy.ps1              # fetch + build + test + deploy
#   .\scripts\deploy.ps1 -SkipFetch   # build + test + deploy (reuse current data)
#   .\scripts\deploy.ps1 -SkipTests   # fetch + build + deploy
#
# Requires: `wrangler login` once (or CLOUDFLARE_API_TOKEN env var).

param(
    [switch]$SkipFetch,
    [switch]$SkipTests
)
$ErrorActionPreference = 'Stop'

$root = Split-Path $PSScriptRoot
Set-Location $root

$project  = 'wow-forever-gold'
$siteDir  = Join-Path $root 'site'
$wrangler = Join-Path $root 'node_modules\wrangler\bin\wrangler.js'

if (-not (Test-Path $wrangler)) { throw 'wrangler not installed — run: npm.cmd install' }
if (-not $SkipFetch) {
    Write-Host '== Refreshing prices and rebuilding ==' -ForegroundColor Cyan
    & (Join-Path $root 'update_all.ps1')
    if ($LASTEXITCODE -ne 0) { throw 'update_all.ps1 failed' }
}

if (-not $SkipTests) {
    Write-Host '== Running test suite ==' -ForegroundColor Cyan
    python -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw 'tests failed — not deploying' }
}

Write-Host '== Assembling site/ ==' -ForegroundColor Cyan
if (Test-Path $siteDir) { Remove-Item $siteDir -Recurse -Force }
New-Item -ItemType Directory -Path $siteDir | Out-Null
Copy-Item (Join-Path $root 'index.html')                  $siteDir
Copy-Item (Join-Path $root 'dashboard.html')              $siteDir
Copy-Item (Join-Path $root 'WoW_Forever_Gold_Farms.xlsx') $siteDir
Copy-Item (Join-Path $root '_headers')                    $siteDir
New-Item -ItemType Directory -Path (Join-Path $siteDir 'data') | Out-Null
Copy-Item (Join-Path $root 'data\price_history.json') (Join-Path $siteDir 'data\price_history.json')

Write-Host '== Ensuring Pages project exists ==' -ForegroundColor Cyan
# Wrangler exits non-zero (writing to stderr) when the project already exists;
# that is fine, so don't let ErrorActionPreference=Stop turn it into a failure.
$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
& node $wrangler pages project create $project --production-branch main 2>&1 | Out-Null
$ErrorActionPreference = $prevEap

Write-Host "== Deploying to Cloudflare Pages ($project) ==" -ForegroundColor Cyan
$deployArgs = @($wrangler, 'pages', 'deploy', $siteDir, '--project-name', $project, '--branch', 'main')
if (Get-Command git -ErrorAction SilentlyContinue) {
    $sha = git rev-parse HEAD 2>$null
    if ($sha) { $deployArgs += @('--commit-hash', $sha) }
}
& node @deployArgs
if ($LASTEXITCODE -ne 0) { throw 'wrangler pages deploy failed' }

Write-Host ''
Write-Host "Done. Live at: https://$project.pages.dev" -ForegroundColor Green