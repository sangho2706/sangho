@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"

REM exe 를 만들지 않고 바로 실행한다. 처음 한 번은 필요한 패키지를 설치한다(1~3분).
set "VENV=.venv"
if exist "%VENV%\Scripts\python.exe" goto :run

set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if defined PY goto :install
python --version 2>nul | find "Python" >nul && set "PY=python"
if defined PY goto :install
echo [실패] 파이썬이 없습니다. https://www.python.org/downloads/ 에서 설치하고
echo        첫 화면의 "Add python.exe to PATH" 를 꼭 체크하세요.
goto :fail

:install
echo 처음 실행: 필요한 패키지를 설치합니다. 1~3분 걸립니다...
%PY% -m venv "%VENV%" || goto :fail
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip --quiet --disable-pip-version-check
"%VENV%\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check || goto :fail

:run
if not exist ".env" copy /y ".env.example" ".env" >nul
"%VENV%\Scripts\python.exe" app.py
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo [오류] 위 마지막 줄을 복사해서 알려주세요. debug_run.bat 으로 자세한 원인을 볼 수 있습니다.
pause
exit /b 1
