@echo off
rem RANGEDL launcher
cd /d "%~dp0"
if exist "dist\RANGEDL.exe" (
  start "" "dist\RANGEDL.exe"
) else (
  start "" pythonw app.py
)
