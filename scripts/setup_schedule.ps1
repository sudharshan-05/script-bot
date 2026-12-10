# Create or update the TechNewsDaily scheduled task.
#
# Fires daily at 1:00 PM and again at logon, so the run happens whenever the
# laptop is actually on. run_daily.py's once-per-day guard skips any extra
# trigger once outputs/YYYY-MM-DD.md exists, so the day is never generated twice.
#
# Run from an elevated PowerShell if the existing task was registered
# differently:  powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup_schedule.ps1

$ErrorActionPreference = "Stop"

$TaskName = "TechNewsDaily"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $ProjectRoot "scripts\run_daily.py"

if (-not (Test-Path $Runner)) {
    throw "Runner not found: $Runner"
}

# pythonw.exe runs the agent silently (no console window).
$pythonw = $null
$python = Get-Command python -ErrorAction SilentlyContinue
if ($python) {
    $candidate = Join-Path (Split-Path -Parent $python.Source) "pythonw.exe"
    if (Test-Path $candidate) { $pythonw = $candidate }
}
if (-not $pythonw) {
    $candidate = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\pythonw.exe"
    if (Test-Path $candidate) { $pythonw = $candidate }
}
if (-not $pythonw) {
    throw "pythonw.exe not found. Install Python or edit this script with the full path."
}

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Runner`"" -WorkingDirectory $ProjectRoot

$dailyTrigger = New-ScheduledTaskTrigger -Daily -At "1:00PM"
$logonTrigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Set-ScheduledTask -TaskName $TaskName `
        -Action $action -Trigger @($dailyTrigger, $logonTrigger) -Settings $settings | Out-Null
    Write-Host "Updated scheduled task '$TaskName'."
} else {
    Register-ScheduledTask -TaskName $TaskName `
        -Action $action -Trigger @($dailyTrigger, $logonTrigger) -Settings $settings `
        -Description "Daily tech news & Reel scripts (once per day)." | Out-Null
    Write-Host "Registered scheduled task '$TaskName'."
}

$task = Get-ScheduledTask -TaskName $TaskName
"`nTriggers:" | Write-Host
$task.Triggers | Format-List * | Out-String | Write-Host
"Settings:" | Write-Host
$task.Settings | Format-List StartWhenAvailable, DisallowStartIfOnBatteries, StopIfGoingOnBatteries, ExecutionTimeLimit | Out-String | Write-Host
