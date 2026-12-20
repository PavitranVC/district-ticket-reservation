<#
.SYNOPSIS
    Registers or unregisters a non-admin Windows logon Scheduled Task for start_seat_tracker.bat.

.EXAMPLE
    .\scripts\register_seat_tracker_task.ps1
    .\scripts\register_seat_tracker_task.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [switch]$Unregister,
    [string]$TaskName = "DistrictPalazzoSeatTracker"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$batPath = Join-Path $repoRoot "start_seat_tracker.bat"

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Host "[INFO] Scheduled task '$TaskName' is not registered."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[OK] Unregistered scheduled task '$TaskName'."
    exit 0
}

if (-not (Test-Path -LiteralPath $batPath)) {
    throw "Launcher not found at '$batPath'."
}

$currentUser = if ([string]::IsNullOrWhiteSpace($env:USERDOMAIN)) {
    $env:USERNAME
} else {
    "$env:USERDOMAIN\$env:USERNAME"
}

$action = New-ScheduledTaskAction `
    -Execute "cmd.exe" `
    -Argument "/c start `"`" /min `"$batPath`"" `
    -WorkingDirectory $repoRoot

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser

$principal = New-ScheduledTaskPrincipal `
    -UserId $currentUser `
    -LogonType Interactive `
    -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Launches the Palazzo read-only seat timeline tracker minimized on user logon." `
    -Force | Out-Null

Write-Host "[OK] Registered logon task '$TaskName' for $currentUser -> $batPath (minimized)."
Write-Host "     To remove later: .\scripts\register_seat_tracker_task.ps1 -Unregister"
