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

$CfgPath = Join-Path $Root "config.yaml"
if (-not (Test-Path $CfgPath)) {
    Copy-Item (Join-Path $Root "config.example.yaml") $CfgPath
    Write-Host "[Init] Created config.yaml from config.example.yaml" -ForegroundColor Yellow
}

$Port = 8765
try {
    $cfgText = Get-Content $CfgPath -Raw -Encoding UTF8
    if ($cfgText -match '(?m)^\s*port:\s*(\d+)') {
        $Port = [int]$Matches[1]
    }
} catch {}

$Url = "http://127.0.0.1:$Port"
Write-Host "[Start] Launching WeChat 4.x AI Auto-Responder Console at $Url" -ForegroundColor Green

if ($OpenBrowser) {
    Start-Job -ScriptBlock {
        param($p, $u)
        for ($i = 0; $i -lt 30; $i++) {
            try {
                $tcp = New-Object System.Net.Sockets.TcpClient
                $tcp.Connect("127.0.0.1", $p)
                $tcp.Close()
                Start-Process $u
                break
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
    } -ArgumentList $Port, $Url | Out-Null
}

Push-Location $Root
try {
    & $Py -m app.main
} finally {
    Pop-Location
}
