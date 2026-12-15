# ============================================================================
# Unified Monitoring Dashboard — OFFLINE Production Install
# For servers with NO internet access (e.g. 10.19.53.40)
#
# Prerequisites: Python 3.11+ installed on the server
# Usage: Copy the entire SAMIX-Production folder to C:\samix, then run:
#   cd C:\samix
#   powershell -ExecutionPolicy Bypass -File deploy\install-offline.ps1
# ============================================================================

param(
    [string]$InstallDir = "C:\samix",
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"

Write-Host "============================================" -ForegroundColor Cyan
Write-Host " SAMIX — Offline Production Install" -ForegroundColor Cyan
Write-Host " Server: 10.19.53.40" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

Set-Location $InstallDir

# --- 1. Check Python ------------------------------------------------------
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "[ERROR] Python not found!" -ForegroundColor Red
    Write-Host "Install Python 3.11+ and add to PATH first." -ForegroundColor Red
    exit 1
}
$ver = python --version 2>&1
Write-Host "[1/5] $ver" -ForegroundColor Green

# --- 2. Create venv -------------------------------------------------------
Write-Host "[2/5] Creating virtual environment ..." -ForegroundColor Yellow
$venvDir = "$InstallDir\.venv"
if (-not (Test-Path "$venvDir\Scripts\python.exe")) {
    python -m venv $venvDir
}
Write-Host "       .venv ready" -ForegroundColor Green

# --- 3. Install from local wheels -----------------------------------------
Write-Host "[3/5] Installing dependencies from local wheels ..." -ForegroundColor Yellow
& "$venvDir\Scripts\pip.exe" install --upgrade pip --no-index --find-links "$InstallDir\wheels" 2>$null
& "$venvDir\Scripts\pip.exe" install --no-index --find-links "$InstallDir\wheels" -r "$InstallDir\requirements-win.txt"
Write-Host "       All dependencies installed." -ForegroundColor Green

# --- 4. Configuration -----------------------------------------------------
Write-Host "[4/5] Setting up configuration ..." -ForegroundColor Yellow

if (-not (Test-Path "$InstallDir\.env")) {
    Copy-Item "$InstallDir\.env.example" "$InstallDir\.env"
    # Auto-set production defaults
    (Get-Content "$InstallDir\.env") `
        -replace 'MOCK_MODE=true', 'MOCK_MODE=false' `
        -replace 'TLS_VERIFY=false', 'TLS_VERIFY=false' |
        Set-Content "$InstallDir\.env"
    Write-Host "       Created .env (MOCK_MODE=false)" -ForegroundColor Green
    Write-Host "       *** EDIT .env to enable features (AI, Topology, etc.) ***" -ForegroundColor Red
} else {
    Write-Host "       .env exists — keeping it." -ForegroundColor Green
}

if (-not (Test-Path "$InstallDir\servers.yaml")) {
    Copy-Item "$InstallDir\servers.example.yaml" "$InstallDir\servers.yaml"
    Write-Host "       Created servers.yaml — FILL IN credentials!" -ForegroundColor Red
} else {
    Write-Host "       servers.yaml exists — keeping it." -ForegroundColor Green
}

# Create logs directory
if (-not (Test-Path "$InstallDir\logs")) {
    New-Item -ItemType Directory -Path "$InstallDir\logs" -Force | Out-Null
}

# --- 5. Install Windows service -------------------------------------------
Write-Host "[5/5] Installing Windows service ..." -ForegroundColor Yellow

$nssmExe = "$InstallDir\nssm\nssm-2.24\win64\nssm.exe"
$serviceName = "SAMIX-Dashboard"

if (Test-Path $nssmExe) {
    # Remove old service if exists
    & $nssmExe stop $serviceName 2>$null
    & $nssmExe remove $serviceName confirm 2>$null

    $uvicorn = "$InstallDir\.venv\Scripts\uvicorn.exe"
    & $nssmExe install $serviceName $uvicorn "app.main:app --host 0.0.0.0 --port $Port --workers 2"
    & $nssmExe set $serviceName AppDirectory $InstallDir
    & $nssmExe set $serviceName DisplayName "SAMIX Unified Monitoring Dashboard"
    & $nssmExe set $serviceName Description "Unified monitoring dashboard — Zabbix, Dynatrace, NNMi, SiteScope"
    & $nssmExe set $serviceName Start SERVICE_AUTO_START
    & $nssmExe set $serviceName AppStdout "$InstallDir\logs\service-stdout.log"
    & $nssmExe set $serviceName AppStderr "$InstallDir\logs\service-stderr.log"
    & $nssmExe set $serviceName AppRotateFiles 1
    & $nssmExe set $serviceName AppRotateBytes 10485760

    Write-Host "       Service installed." -ForegroundColor Green
} else {
    Write-Host "       NSSM not found — skipping service install." -ForegroundColor Yellow
    Write-Host "       You can start manually:" -ForegroundColor Yellow
    Write-Host "       .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port $Port" -ForegroundColor White
}

# --- Done ------------------------------------------------------------------
Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host " Installation Complete!" -ForegroundColor Green
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "Next steps:" -ForegroundColor Yellow
Write-Host "  1. Edit C:\samix\servers.yaml — add your server credentials" -ForegroundColor White
Write-Host "  2. Edit C:\samix\.env — verify settings" -ForegroundColor White
Write-Host "  3. Start:" -ForegroundColor White
Write-Host "     net start SAMIX-Dashboard" -ForegroundColor Cyan
Write-Host "     (or: .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port $Port)" -ForegroundColor Gray
Write-Host ""
Write-Host "  Dashboard URL:  http://10.19.53.40:$Port" -ForegroundColor Cyan
Write-Host "  Team access:    Any browser on the network" -ForegroundColor Cyan
Write-Host ""
