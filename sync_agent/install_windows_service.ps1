<#
.SYNOPSIS
    Installs the Read-Only Tally Sync Agent as a silent Windows background task
    that starts automatically when the office PC boots and restarts on failure.
.EXAMPLE
    .\sync_agent\install_windows_service.ps1
#>

param(
    [string]$TaskName = "TallyAISyncAgent",
    [string]$ProjectDir = (Resolve-Path "$PSScriptRoot\..").Path
)

$PythonExe = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
}
if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtual environment not found at $ProjectDir\.venv. Run 'python -m venv .venv' and install requirements-agent.txt first."
    exit 1
}

$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "-m sync_agent.agent" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtStartup

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Read-only TallyPrime to Cloud Database incremental sync agent" `
    -Force

Write-Host "Installed background task '$TaskName'. Starting it now..." -ForegroundColor Green
Start-ScheduledTask -TaskName $TaskName
Write-Host "Done! Tally Sync Agent is now running silently in the background." -ForegroundColor Green
