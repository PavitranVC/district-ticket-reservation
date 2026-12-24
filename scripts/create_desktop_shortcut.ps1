# Puts a "Seat tracker" shortcut on this user's desktop. Run again to repair it.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { throw "The Python environment is missing. See README, Environment Setup." }
$path = Join-Path ([Environment]::GetFolderPath("Desktop")) "Seat tracker.lnk"
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
$shortcut.TargetPath = $python
$shortcut.Arguments = '"' + (Join-Path $root "seat_app.py") + '"'
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = Join-Path $root "src\app_page\app.ico"
$shortcut.Description = "Seat tracker"
$shortcut.Save()
Write-Output "Shortcut created on the desktop: Seat tracker"
