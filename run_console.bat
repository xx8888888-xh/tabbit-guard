@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [Tabbit Guard] .venv not found. Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
  pause
  exit /b 1
)
".venv\Scripts\python.exe" run.py %*
