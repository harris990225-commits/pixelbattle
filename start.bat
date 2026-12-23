@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -r requirements.txt -q
if errorlevel 1 (
  echo Package install failed. Python 3.12 or 3.13 is recommended.
  pause
  exit /b 1
)
where pythonw >nul 2>nul
if errorlevel 1 (
  python launcher.py
) else (
  start "" pythonw launcher.py
)
