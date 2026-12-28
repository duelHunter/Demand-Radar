@echo off
cd /d "%~dp0"
title Demand Radar
if not exist ".venv\Scripts\python.exe" (
  echo The .venv folder is missing. Set up the project first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m demandradar
if errorlevel 1 pause
