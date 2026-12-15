@echo off
setlocal
cd /d "%~dp0"
title Jarvis
set "PATH=%PATH%;%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;C:\Program Files\Git\cmd;%USERPROFILE%\.local\bin"

echo ================= Jarvis setup =================

rem ---- 1) Python 3.10+
call :findpy
if not defined PY (
  echo [1/5] Installing Python ^(automatic, please wait^) ...
  winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
  call :findpy
)
if not defined PY (
  echo [ERROR] Python could not be installed automatically.
  echo         Install it from https://www.python.org/downloads/ ^(check "Add python.exe to PATH"^) and run this file again.
  pause
  exit /b 1
)
echo [1/5] Python OK

rem ---- 2) Git
where git >nul 2>nul
if errorlevel 1 (
  echo [2/5] Installing Git ^(automatic, please wait^) ...
  winget install -e --id Git.Git --silent --accept-package-agreements --accept-source-agreements
)
where git >nul 2>nul
if errorlevel 1 (
  echo [WARN] Git is not installed. New projects need Git: https://git-scm.com/download/win
) else (
  echo [2/5] Git OK
)

rem ---- 3) Claude Code
set "CLAUDE=%USERPROFILE%\.local\bin\claude.exe"
if not exist "%CLAUDE%" (
  echo [3/5] Installing Claude Code ^(automatic^) ...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
)
if not exist "%CLAUDE%" (
  echo [WARN] Claude Code was not installed. Set ANTHROPIC_API_KEY instead, or see https://claude.com/product/claude-code
) else (
  echo [3/5] Claude Code OK
)

rem ---- 4) Python environment
if not exist ".venv\Scripts\python.exe" (
  echo [4/5] Creating environment ^(first run only, a few minutes^) ...
  %PY% -m venv .venv
  if errorlevel 1 ( echo [ERROR] venv failed & pause & exit /b 1 )
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 ( echo [ERROR] pip install failed & pause & exit /b 1 )
)
echo [4/5] Environment OK

rem ---- 5) Claude login check ^(only until it succeeds once^)
if not "%ANTHROPIC_API_KEY%"=="" goto start
if exist "%USERPROFILE%\.jarvis\login_ok" goto start
echo [5/5] Checking Claude login ...
".venv\Scripts\python.exe" -m jarvis.doctor
if %errorlevel%==0 goto start
if %errorlevel%==2 (
  echo.
  echo ===== LOGIN NEEDED ^(one time^) =====
  echo A browser will open. Log in with your Claude account ^(subscription^) and click Authorize.
  echo If a text screen appears instead, press Enter, choose option 1 "Claude account with subscription",
  echo log in, then type /exit .
  echo.
  "%CLAUDE%" auth login
  if errorlevel 1 "%CLAUDE%"
  ".venv\Scripts\python.exe" -m jarvis.doctor
)

:start
echo.
echo Starting Jarvis ...
:run
".venv\Scripts\python.exe" -m jarvis.desktop
if %errorlevel%==75 (
  echo Restarting after update ...
  goto run
)
pause
exit /b 0

:findpy
set "PY="
py -3 -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>nul && set "PY=python"
exit /b 0
