<#
.SYNOPSIS
    Register or unregister the District Ticket Watcher Firefox Native Messaging host (non-admin HKCU).
.PARAMETER Unregister
    Remove the HKCU registry entry and generated manifest JSON.
#>
[CmdletBinding()]
param(
    [switch]$Unregister
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$HostName = "com.ticketreservation.keysync"
$AllowedExtension = "district-ticket-watcher@ticket-reservation.local"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$NativeHostDir = Join-Path $RepoRoot "native_host"
$ManifestPath = Join-Path $NativeHostDir "$HostName.json"
$BatchPath = Join-Path $NativeHostDir "sync_host.bat"
$RegPath = "HKCU:\Software\Mozilla\NativeMessagingHosts\$HostName"

if ($Unregister) {
    if (Test-Path -LiteralPath $RegPath) {
        Remove-Item -LiteralPath $RegPath -Force
        Write-Host "Removed registry key: $RegPath"
    } else {
        Write-Host "Registry key not present: $RegPath"
    }
    if (Test-Path -LiteralPath $ManifestPath) {
        Remove-Item -LiteralPath $ManifestPath -Force
        Write-Host "Removed manifest: $ManifestPath"
    } else {
        Write-Host "Manifest not present: $ManifestPath"
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $BatchPath)) {
    throw "Native host launcher not found: $BatchPath"
}

$AbsoluteBatchPath = (Resolve-Path -LiteralPath $BatchPath).Path
$ManifestObject = [ordered]@{
    name               = $HostName
    description        = "District Ticket Watcher local DPAPI credential sync host"
    path               = $AbsoluteBatchPath
    type               = "stdio"
    allowed_extensions = @($AllowedExtension)
}
$ManifestJson = $ManifestObject | ConvertTo-Json -Depth 4
# Write UTF-8 without BOM for strict Firefox Native Messaging JSON parsing.
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($ManifestPath, $ManifestJson + "`n", $Utf8NoBom)

if (-not (Test-Path -LiteralPath $RegPath)) {
    New-Item -Path $RegPath -Force | Out-Null
}
Set-Item -LiteralPath $RegPath -Value $ManifestPath

Write-Host "Registered native messaging host: $HostName"
Write-Host "  Manifest: $ManifestPath"
Write-Host "  Launcher: $AbsoluteBatchPath"
Write-Host "  Registry: $RegPath"
