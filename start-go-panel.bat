@echo off
setlocal
cd /d "%~dp0"
if exist "python\python.exe" (
  "python\python.exe" -X utf8 -u "%~dp0wb_upgrade.py" %*
) else (
  python -X utf8 -u "%~dp0wb_upgrade.py" %*
)
if errorlevel 1 (
  pause
  exit /b 1
)
