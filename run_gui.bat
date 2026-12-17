@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
title XQ Console

where py >nul 2>nul
if errorlevel 1 goto use_python
set "PY=py -3.11"
goto check_python

:use_python
where python >nul 2>nul
if errorlevel 1 goto no_python
set "PY=python"

:check_python
%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
if errorlevel 1 goto no_python

%PY% -c "import yaml,pandas" >nul 2>nul
if errorlevel 1 (
  echo [XQ] Installing Python dependencies...
  %PY% -m pip install -r "%~dp0requirements.txt"
  if errorlevel 1 goto deps_error
)

echo.
echo ============================================================
echo   XQ Console
echo   Local GUI: http://127.0.0.1:8765
echo   Press Ctrl+C or close this window to stop.
echo ============================================================
echo.

%PY% -m xq.gui --host 127.0.0.1 --port 8765
if errorlevel 1 goto gui_error
exit /b 0

:no_python
echo.
echo [XQ] Python 3.11+ was not found.
echo Install Python 3.11 and ensure "py" or "python" is available in PATH.
pause
exit /b 1

:deps_error
echo.
echo [XQ] Dependency installation failed.
pause
exit /b 1

:gui_error
echo.
echo [XQ] GUI exited with an error.
echo If port 8765 is already in use, close the previous XQ Console.
pause
exit /b 1
