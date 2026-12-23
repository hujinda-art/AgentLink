@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m agent_harness.launch_panel
) else (
    python -m agent_harness.launch_panel
)
if errorlevel 1 (
    pause
    exit /b 1
)
