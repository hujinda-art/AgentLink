@echo off
setlocal
cd /d "%~dp0" || exit /b 1
".venv\Scripts\python.exe" -m agent_harness.instances start release release2 --open
if errorlevel 1 pause
