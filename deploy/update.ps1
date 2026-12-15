# ============================================================================
# Unified Monitoring Dashboard — Quick Update Script
# Downloads the latest code from GitHub and restarts the service.
# Run as Administrator in PowerShell.
# ============================================================================

param(
    [string]$InstallDir = "C:\samix",
    [string]$Branch = "claude/unified-monitoring-dashboard-6f9leu",
    [string]$ServiceName = "SAMIX-Dashboard"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

Write-Host "Updating SAMIX Dashboard ..." -ForegroundColor Cyan

# Stop the service if running
$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -eq "Running") {
    Write-Host "Stopping service ..." -ForegroundColor Yellow
    net stop $ServiceName
    Start-Sleep -Seconds 2
}

Set-Location $InstallDir

# Download and extract
$zipUrl = "https://github.com/MasterSami/Unified-Monitoring-Dashboard/archive/refs/heads/$Branch.zip"
$zipFile = "$InstallDir\source.zip"
$extractDir = "$InstallDir\source"

Write-Host "Downloading latest code ..." -ForegroundColor Yellow
Invoke-WebRequest -Uri $zipUrl -OutFile $zipFile -UseBasicParsing
Expand-Archive -Path $zipFile -DestinationPath $extractDir -Force

$innerDir = Get-ChildItem $extractDir -Directory | Select-Object -First 1

# Preserve user config, overwrite everything else
$preserve = @(".env", "servers.yaml", "logs", ".venv", "nssm", "dashboard.db")
Get-ChildItem $innerDir.FullName | ForEach-Object {
    if ($preserve -contains $_.Name) {
        Write-Host "  Keeping $($_.Name)" -ForegroundColor Gray
        return
    }
    $dest = Join-Path $InstallDir $_.Name
    if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
    Copy-Item $_.FullName $dest -Recurse -Force
}

Remove-Item $zipFile -Force
Remove-Item $extractDir -Recurse -Force

# Update dependencies
Write-Host "Updating dependencies ..." -ForegroundColor Yellow
& "$InstallDir\.venv\Scripts\pip.exe" install -r "$InstallDir\requirements.txt" --quiet

# Start the service
if ($svc) {
    Write-Host "Starting service ..." -ForegroundColor Yellow
    net start $ServiceName
}

Write-Host ""
Write-Host "Update complete!" -ForegroundColor Green
Write-Host "Dashboard: http://10.19.53.40:8000" -ForegroundColor Cyan
