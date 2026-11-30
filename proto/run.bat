@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

rem 默认使用 conda 环境 caddxf；可用 set RAILWIRE_PY=... 覆盖
set "PY=%RAILWIRE_PY%"
if "%PY%"=="" set "PY=D:\Anaconda\envs\caddxf\python.exe"
if not exist "%PY%" set "PY=python"

cd /d "%~dp0"

if /i "%~1"=="serve" (
  echo [railwire] 启动本地界面：http://127.0.0.1:8765/
  "%PY%" -X utf8 -m railwire.cli serve --port 8765
  goto :eof
)

echo [railwire] 解释器：%PY%
"%PY%" -X utf8 -m railwire.cli demo
echo.
echo [railwire] 产物在 out\ 目录；跑界面用： run.bat serve
pause
