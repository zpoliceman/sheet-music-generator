@echo off
chcp 65001 >nul
cd /d "%~dp0程序"
".venv-gpu\Scripts\python.exe" -B -X utf8 "tools\guitar_pattern_preview.py" --open %*
if errorlevel 1 pause
