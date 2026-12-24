@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PYTHON_EXE=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYTHON_EXE%" (
    echo [ERROR] Python venv not found at "%PYTHON_EXE%"
    pause
    exit /b 1
)

start "" "%PYTHON_EXE%" "%~dp0seat_app.py"
endlocal
