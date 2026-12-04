param(
    [switch]$OpenBrowser = $true
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root ".venv\Scripts\python.exe"

if (-not (Test-Path $Py)) {
    Write-Host "[Init] Creating virtual environment..." -ForegroundColor Cyan
    python -m venv --system-site-packages (Join-Path $Root ".venv")
    & $Py -m pip install -r (Join-Path $Root "requirements.txt")
}

if (-not (Test-Path (Join-Path $Root "config.yaml"))) {
    Copy-Item (Join-Path $Root "config.example.yaml") (Join-Path $Root "config.yaml")
    Write-Host "[Init] Created config.yaml from config.example.yaml" -ForegroundColor Yellow
}

$Url = "http://127.0.0.1:8765"
Write-Host "[Start] Launching WeChat 4.x AI Auto-Responder Console at $Url" -ForegroundColor Green
if ($OpenBrowser) {
    Start-Process $Url
}
Push-Location $Root
try {
    & $Py -m app.main
} finally {
    Pop-Location
}
