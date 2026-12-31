@echo off
setlocal
cd /d "%~dp0"
title SysPulse Monitor

rem 1) 优先启动打包好的桌面客户端（独立窗口，无需 Python 环境）
if exist "SysPulse.exe" (
  start "" "SysPulse.exe" %*
  exit /b 0
)

rem 2) 没有 exe 时，回退为源码方式启动（需要 Python 3.9+ 与 psutil）
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  echo [ERROR] SysPulse.exe not found, and Python 3.9+ is not installed.
  echo Please run SysPulse.exe directly, or install Python and retry.
  pause
  exit /b 1
)

%PY% -c "import psutil" >nul 2>nul
if errorlevel 1 (
  echo Installing dependency psutil ...
  %PY% -m pip install -q psutil
)

echo SysPulse.exe not found, starting from source ...
%PY% monitor.py %*
if errorlevel 1 pause
