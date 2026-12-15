# ============================================================================
# Unified Monitoring Dashboard — Windows Service Management
# Uses NSSM (Non-Sucking Service Manager) to run uvicorn as a service.
# Run as Administrator.
# ============================================================================

param(
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$Start,
    [switch]$Stop,
    [switch]$Restart,
    [switch]$Status,
    [string]$InstallDir = "C:\samix",
    [string]$ServiceName = "SAMIX-Dashboard",
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$nssmUrl = "https://nssm.cc/release/nssm-2.24.zip"
$nssmDir = "$InstallDir\nssm"
$nssmExe = "$nssmDir\nssm-2.24\win64\nssm.exe"

function Ensure-NSSM {
    if (Test-Path $nssmExe) { return }
    Write-Host "Downloading NSSM ..." -ForegroundColor Yellow
    $zip = "$InstallDir\nssm.zip"
    Invoke-WebRequest -Uri $nssmUrl -OutFile $zip -UseBasicParsing
    Expand-Archive $zip -DestinationPath $nssmDir -Force
    Remove-Item $zip -Force
    Write-Host "NSSM ready." -ForegroundColor Green
}

if ($Install) {
    Ensure-NSSM
    $uvicorn = "$InstallDir\.venv\Scripts\uvicorn.exe"
    if (-not (Test-Path $uvicorn)) {
        Write-Host "ERROR: $uvicorn not found. Run install.ps1 first." -ForegroundColor Red
        exit 1
    }

    & $nssmExe install $ServiceName $uvicorn "app.main:app --host 0.0.0.0 --port $Port --workers 2"
    & $nssmExe set $ServiceName AppDirectory $InstallDir
    & $nssmExe set $ServiceName DisplayName "SAMIX Unified Monitoring Dashboard"
    & $nssmExe set $ServiceName Description "Unified monitoring dashboard for Zabbix, Dynatrace, NNMi"
    & $nssmExe set $ServiceName Start SERVICE_AUTO_START
    & $nssmExe set $ServiceName AppStdout "$InstallDir\logs\service-stdout.log"
    & $nssmExe set $ServiceName AppStderr "$InstallDir\logs\service-stderr.log"
    & $nssmExe set $ServiceName AppRotateFiles 1
    & $nssmExe set $ServiceName AppRotateBytes 10485760

    if (-not (Test-Path "$InstallDir\logs")) {
        New-Item -ItemType Directory -Path "$InstallDir\logs" -Force | Out-Null
    }

    Write-Host ""
    Write-Host "Service '$ServiceName' installed!" -ForegroundColor Green
    Write-Host "Start it with:  .\deploy\service.ps1 -Start" -ForegroundColor Cyan
    Write-Host "Or:             net start $ServiceName" -ForegroundColor Cyan
}

if ($Uninstall) {
    Ensure-NSSM
    & $nssmExe stop $ServiceName 2>$null
    & $nssmExe remove $ServiceName confirm
    Write-Host "Service '$ServiceName' removed." -ForegroundColor Yellow
}

if ($Start) {
    net start $ServiceName
    Write-Host "Service started." -ForegroundColor Green
    Write-Host "Dashboard: http://10.19.53.40:$Port" -ForegroundColor Cyan
}

if ($Stop) {
    net stop $ServiceName
    Write-Host "Service stopped." -ForegroundColor Yellow
}

if ($Restart) {
    net stop $ServiceName 2>$null
    Start-Sleep -Seconds 2
    net start $ServiceName
    Write-Host "Service restarted." -ForegroundColor Green
}

if ($Status) {
    $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($svc) {
        Write-Host "Service: $($svc.DisplayName)" -ForegroundColor Cyan
        Write-Host "Status:  $($svc.Status)" -ForegroundColor $(if ($svc.Status -eq "Running") {"Green"} else {"Yellow"})
    } else {
        Write-Host "Service '$ServiceName' not found." -ForegroundColor Red
    }
}
