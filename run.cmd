@echo off
REM dsh launcher for Windows: double-click, or run it inside the VS Code terminal.
REM Uses the real model when .env has DSH_API_KEY, otherwise falls back to --mock
REM (mock still calls web_search / web_fetch for real, it just skips the LLM).
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if not exist ".venv\Scripts\python.exe" (
  echo [dsh] .venv not found. Run these first:
  echo     python -m venv .venv
  echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)

set "MODE=--mock"
if exist ".env" findstr /c:"DSH_API_KEY=sk-" ".env" >nul 2>&1 && set "MODE="

".venv\Scripts\python.exe" -m dsh %MODE% %*
pause
