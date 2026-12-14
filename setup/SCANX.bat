@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0.."
set PYTHONUTF8=1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m bridge.mobile --tailscale
) else if exist "%USERPROFILE%\Documents\gazik-diagnost\.venv\Scripts\python.exe" (
    "%USERPROFILE%\Documents\gazik-diagnost\.venv\Scripts\python.exe" -m bridge.mobile --tailscale
) else (
    where py >nul 2>nul
    if errorlevel 1 (python -m bridge.mobile --tailscale) else (py -3 -m bridge.mobile --tailscale)
)
pause
