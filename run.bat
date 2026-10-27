@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto :noenv
if "%~1"=="" goto :usage
goto :run


:noenv
echo [x] .venv not found.
echo     Run these in this folder first:
echo       python -m venv .venv
echo       .venv\Scripts\python.exe -m pip install -r requirements.txt
echo       .venv\Scripts\python.exe -m playwright install chromium
pause
exit /b 2


:usage
".venv\Scripts\python.exe" tools\usage.py
pause
exit /b 0


:run
".venv\Scripts\python.exe" -m xianyu %*
set RC=%ERRORLEVEL%
if "%RC%"=="0" exit /b 0
echo.
echo [exit code %RC%] see logs folder for details
pause
exit /b %RC%
