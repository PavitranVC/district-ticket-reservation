@echo off
setlocal EnableExtensions
title District Palazzo Seat Tracker (Auto)
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
set "LOG_FILE=%~dp0logs\seat_tracker_auto.log"
set "LOCK_FILE=%~dp0logs\seat_tracker.lock"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Python venv not found at "%PYTHON_EXE%"
    echo Create it first: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    echo [%date% %time%] [ERROR] Python venv not found at "%PYTHON_EXE%">>"%LOG_FILE%"
    exit /b 1
)

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Continue'; " ^
  "$py = $env:PYTHON_EXE; $log = $env:LOG_FILE; $lockPath = $env:LOCK_FILE; " ^
  "$lockStream = $null; " ^
  "try { " ^
  "  $lockStream = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None); " ^
  "} catch [System.IO.IOException] { " ^
  "  $msg = ('[{0}] [SKIP] Seat tracker is already running (lock held: {1}).' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $lockPath); " ^
  "  Write-Host $msg; Add-Content -LiteralPath $log -Value $msg -Encoding UTF8; " ^
  "  exit 0; " ^
  "} " ^
  "try { " ^
  "  $pidBytes = [System.Text.Encoding]::UTF8.GetBytes([string]$PID); " ^
  "  $lockStream.SetLength(0); $lockStream.Write($pidBytes, 0, $pidBytes.Length); $lockStream.Flush(); " ^
  "  $backoff = 15; $maxBackoff = 120; " ^
  "  while ($true) { " ^
  "    $started = Get-Date; " ^
  "    $banner = ('[{0}] [START] Launching track_pattern.py --track-seats --seat-alerts --alert-date 2026-12-27 --alert-time 13:05 --seat-report --phone-relay --headless' -f $started.ToString('yyyy-MM-dd HH:mm:ss')); " ^
  "    Write-Host $banner; Add-Content -LiteralPath $log -Value $banner -Encoding UTF8; " ^
  "    $writer = [System.IO.StreamWriter]::new($log, $true, [System.Text.Encoding]::UTF8); " ^
  "    $writer.AutoFlush = $true; " ^
  "    $exitCode = 1; " ^
  "    try { " ^
  "      & $py -u track_pattern.py --track-seats --seat-alerts --alert-date 2026-12-27 --alert-time 13:05 --seat-report --phone-relay --headless 2>&1 | ForEach-Object { $line = if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }; Write-Host $line; $writer.WriteLine($line) }; " ^
  "      $exitCode = $LASTEXITCODE; " ^
  "    } finally { " ^
  "      $writer.Dispose(); " ^
  "    } " ^
  "    if ($exitCode -eq 0 -or $exitCode -eq 130) { " ^
  "      $doneMsg = ('[{0}] [EXIT] Tracker stopped cleanly (code={1}).' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $exitCode); " ^
  "      Write-Host $doneMsg; Add-Content -LiteralPath $log -Value $doneMsg -Encoding UTF8; " ^
  "      exit $exitCode; " ^
  "    } " ^
  "    $ranSec = ((Get-Date) - $started).TotalSeconds; " ^
  "    if ($ranSec -ge 300) { $backoff = 15 } " ^
  "    $retryMsg = ('[{0}] [CRASH] Tracker exited (code={1}) after {2:N0}s. Restarting in {3}s...' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $exitCode, $ranSec, $backoff); " ^
  "    Write-Host $retryMsg; Add-Content -LiteralPath $log -Value $retryMsg -Encoding UTF8; " ^
  "    Start-Sleep -Seconds $backoff; " ^
  "    $backoff = [Math]::Min($maxBackoff, $backoff * 2); " ^
  "  } " ^
  "} finally { " ^
  "  if ($lockStream -ne $null) { $lockStream.Dispose() } " ^
  "}"
set "EXIT_CODE=%ERRORLEVEL%"
endlocal & exit /b %EXIT_CODE%
