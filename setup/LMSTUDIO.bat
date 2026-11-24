@echo off
chcp 65001 >nul
cd /d "%~dp0.."
".venv\Scripts\python.exe" "setup\register_other_ai.py" "%CD%\.venv\Scripts\python.exe" "%CD%" --lmstudio
pause
