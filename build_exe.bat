@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 建置射雞遊戲.exe

where python >nul 2>nul
if errorlevel 1 (
  echo Python not found. Install Python 3.12 or 3.13 and check "Add Python to PATH".
  pause
  exit /b 1
)

echo [1/2] Installing packages and PyInstaller...
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 (
  echo Package install failed. Python 3.12 or 3.13 is recommended.
  pause
  exit /b 1
)

echo [2/2] Building 射雞遊戲.exe, this takes a few minutes...
python -m PyInstaller --noconfirm --clean --onefile --windowed --name 射雞遊戲 ^
  --add-data "static;static" ^
  --collect-submodules uvicorn --collect-submodules websockets ^
  launcher.py
if errorlevel 1 (
  echo Build failed. See the messages above.
  pause
  exit /b 1
)

echo.
echo Done: dist\射雞遊戲.exe  (double-click it; it can be copied anywhere)
pause
