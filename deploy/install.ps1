# ============================================================================
# Unified Monitoring Dashboard — Production Install Script
# Target: Windows Server 10.19.53.40
# Run as Administrator in PowerShell
# ============================================================================

param(
    [string]$InstallDir = "C:\samix",
    [string]$Branch = "claude/unified-monitoring-dashboard-6f9leu",
    [string]$PythonVersion = "3.11.9",
    [switch]$SkipPython
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"  # speed up Invoke-WebRequest

Write-Host "============================================" -ForegroundColor Cyan
Write-Host " SAMIX — Unified Monitoring Dashboard Setup" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

# --- 1. Create install directory -------------------------------------------
if (-not (Test-Path $InstallDir)) {
    Write-Host "[1/6] Creating $InstallDir ..." -ForegroundColor Yellow
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
} else {
    Write-Host "[1/6] $InstallDir already exists" -ForegroundColor Green
}

Set-Location $InstallDir

# --- 2. Check / install Python ---------------------------------------------
if (-not $SkipPython) {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if (-not $py) {
        Write-Host "[2/6] Python not found — please install Python 3.11+ from python.org" -ForegroundColor Red
        Write-Host "       Make sure to check 'Add Python to PATH' during installation." -ForegroundColor Red
        exit 1
    }
    $ver = python --version 2>&1
    Write-Host "[2/6] Found $ver" -ForegroundColor Green
} else {
    Write-Host "[2/6] Skipping Python check (--SkipPython)" -ForegroundColor Yellow
}

# --- 3. Download latest code -----------------------------------------------
Write-Host "[3/6] Downloading latest code from GitHub ..." -ForegroundColor Yellow

$repoBase = "https://raw.githubusercontent.com/MasterSami/Unified-Monitoring-Dashboard/$Branch"

# Get the file list from the repo — we download all Python source files
# For a full deployment, we do a zip download instead:
$zipUrl = "https://github.com/MasterSami/Unified-Monitoring-Dashboard/archive/refs/heads/$Branch.zip"
$zipFile = "$InstallDir\source.zip"
$extractDir = "$InstallDir\source"

Write-Host "       Downloading archive ..." -ForegroundColor Gray
Invoke-WebRequest -Uri $zipUrl -OutFile $zipFile -UseBasicParsing

if (Test-Path $extractDir) {
    Remove-Item $extractDir -Recurse -Force
}

Write-Host "       Extracting ..." -ForegroundColor Gray
Expand-Archive -Path $zipFile -DestinationPath $extractDir -Force

# Find the extracted folder (GitHub adds a prefix)
$innerDir = Get-ChildItem $extractDir -Directory | Select-Object -First 1

# Copy everything into the install dir
Write-Host "       Copying files ..." -ForegroundColor Gray
Get-ChildItem $innerDir.FullName | ForEach-Object {
    $dest = Join-Path $InstallDir $_.Name
    if (Test-Path $dest) {
        # Don't overwrite .env or servers.yaml (user config)
        if ($_.Name -eq ".env" -or $_.Name -eq "servers.yaml") {
            Write-Host "       Keeping existing $($_.Name)" -ForegroundColor Gray
            return
        }
        Remove-Item $dest -Recurse -Force
    }
    Copy-Item $_.FullName $dest -Recurse -Force
}

# Clean up
Remove-Item $zipFile -Force
Remove-Item $extractDir -Recurse -Force

Write-Host "       Code updated." -ForegroundColor Green

# --- 4. Virtual environment + dependencies ---------------------------------
Write-Host "[4/6] Setting up Python virtual environment ..." -ForegroundColor Yellow

$venvDir = "$InstallDir\.venv"
if (-not (Test-Path "$venvDir\Scripts\python.exe")) {
    python -m venv $venvDir
    Write-Host "       Created .venv" -ForegroundColor Green
} else {
    Write-Host "       .venv already exists" -ForegroundColor Green
}

& "$venvDir\Scripts\pip.exe" install --upgrade pip --quiet
& "$venvDir\Scripts\pip.exe" install -r "$InstallDir\requirements.txt" --quiet
Write-Host "       Dependencies installed." -ForegroundColor Green

# --- 5. Configuration files ------------------------------------------------
Write-Host "[5/6] Checking configuration ..." -ForegroundColor Yellow

if (-not (Test-Path "$InstallDir\.env")) {
    Copy-Item "$InstallDir\.env.example" "$InstallDir\.env"
    Write-Host "       Created .env from template — EDIT IT before starting!" -ForegroundColor Red
    Write-Host "       Key settings to change:" -ForegroundColor Red
    Write-Host "         MOCK_MODE=false" -ForegroundColor White
    Write-Host "         TLS_VERIFY=false  (for internal certs)" -ForegroundColor White
    Write-Host "         ENABLED_COLLECTORS=zabbix,dynatrace,nnmi" -ForegroundColor White
} else {
    Write-Host "       .env exists" -ForegroundColor Green
}

if (-not (Test-Path "$InstallDir\servers.yaml")) {
    Copy-Item "$InstallDir\servers.example.yaml" "$InstallDir\servers.yaml"
    Write-Host "       Created servers.yaml from template — FILL IN credentials!" -ForegroundColor Red
} else {
    Write-Host "       servers.yaml exists" -ForegroundColor Green
}

# --- 6. Summary ------------------------------------------------------------
Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host " Installation complete!" -ForegroundColor Green
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "Before starting:" -ForegroundColor Yellow
Write-Host "  1. Edit $InstallDir\.env  (set MOCK_MODE=false)" -ForegroundColor White
Write-Host "  2. Edit $InstallDir\servers.yaml  (add server credentials)" -ForegroundColor White
Write-Host ""
Write-Host "To start the dashboard:" -ForegroundColor Yellow
Write-Host "  cd $InstallDir" -ForegroundColor White
Write-Host "  .\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000" -ForegroundColor White
Write-Host ""
Write-Host "To run as a Windows service (recommended):" -ForegroundColor Yellow
Write-Host "  .\deploy\service.ps1 -Install" -ForegroundColor White
Write-Host ""
Write-Host "Dashboard URL:  http://10.19.53.40:8000" -ForegroundColor Cyan
Write-Host ""
