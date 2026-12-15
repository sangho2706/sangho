@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3.10+ is not installed. Install from https://www.python.org/downloads/ and check "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating environment ^(first run only, takes a few minutes^) ...
  %PY% -m venv .venv
  if errorlevel 1 ( echo [ERROR] venv failed & pause & exit /b 1 )
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 ( echo [ERROR] pip install failed & pause & exit /b 1 )
)

where claude >nul 2>nul
if errorlevel 1 (
  echo [NOTE] Claude Code login is needed once. Install: https://claude.com/product/claude-code  then run "claude" and log in.
  echo        ^(Or set ANTHROPIC_API_KEY instead.^)
)

echo Starting Jarvis ...
".venv\Scripts\python.exe" -m jarvis.desktop
pause
