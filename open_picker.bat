@echo off
setlocal EnableExtensions
title District Seat Tracker Picker
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    echo [ERROR] Python venv not found at "%PYTHON_EXE%"
    exit /b 1
)

"%PYTHON_EXE%" -u "%~dp0track_movies.py" --picker %*
set "EXIT_CODE=%ERRORLEVEL%"
endlocal & exit /b %EXIT_CODE%
