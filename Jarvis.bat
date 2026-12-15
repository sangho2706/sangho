@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv ( python -m venv .venv && .venv\Scripts\pip install -r requirements.txt )
if "%ANTHROPIC_API_KEY%"=="" echo [경고] ANTHROPIC_API_KEY 환경변수를 설정하세요 ^(setx ANTHROPIC_API_KEY 키값^)
.venv\Scripts\python -m jarvis.desktop
pause
