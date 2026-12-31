@echo off
setlocal
cd /d "%~dp0"
title Build SysPulse.exe

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  echo [ERROR] Python 3.9+ is required to build SysPulse.exe.
  pause
  exit /b 1
)

echo [1/3] Installing build dependencies ...
%PY% -m pip install -q psutil pywebview pyinstaller
if errorlevel 1 (
  echo [ERROR] Failed to install dependencies.
  pause
  exit /b 1
)

echo [2/3] Building single-file windowed exe ...
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name SysPulse ^
  --icon assets\app.ico --version-file assets\version_info.txt ^
  --add-data "static;static" --add-data "assets\app.ico;assets" ^
  --hidden-import webview.platforms.winforms --hidden-import webview.platforms.edgechromium ^
  --exclude-module tkinter --exclude-module PyQt5 --exclude-module PyQt6 --exclude-module PySide6 ^
  --distpath . --workpath build monitor.py
if errorlevel 1 (
  echo [ERROR] Build failed, see output above.
  pause
  exit /b 1
)

echo [3/3] Done. Output: %~dp0SysPulse.exe
pause
