@echo off
setlocal
cd /d "%~dp0"

set "PY=%RAILWIRE_PY%"
if "%PY%"=="" set "PY=D:\Anaconda\envs\caddxf\python.exe"
if not exist "%PY%" set "PY=python"

rem Already running? just open the browser.
powershell -NoProfile -Command "try{(Invoke-WebRequest 'http://127.0.0.1:8765/api/health' -UseBasicParsing -TimeoutSec 2)|Out-Null; exit 0}catch{exit 1}" >nul 2>&1
if not errorlevel 1 (
  echo [railwire] server already running, opening browser...
  start "" http://127.0.0.1:8765/
  timeout /t 2 >nul
  exit /b 0
)

title RailWire Prototype  (http://127.0.0.1:8765/)
echo ============================================================
echo   Indoor Wiring Prototype - local server
echo   URL  : http://127.0.0.1:8765/
echo   Close this window to stop the server.
echo ============================================================
echo.

start "" /b powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:8765/'"

"%PY%" -X utf8 -m railwire.cli serve --port 8765
if errorlevel 1 (
  echo.
  echo [railwire] server exited with an error. python = %PY%
  pause
)
