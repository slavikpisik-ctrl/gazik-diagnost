@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0.."
set "PYTHONUTF8=1"
set "scanx_route=--tailscale"
if /i "%~1"=="--local" set "scanx_route="
if defined scanx_route (
    where tailscale >nul 2>nul
    if errorlevel 1 if not exist "%ProgramFiles%\Tailscale\tailscale.exe" (
        echo Tailscale не найден. Демо доступно на этом ноутбуке.
        set "scanx_route="
    )
)
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m bridge.mobile %scanx_route%
) else if exist "%USERPROFILE%\Documents\gazik-diagnost\.venv\Scripts\python.exe" (
    "%USERPROFILE%\Documents\gazik-diagnost\.venv\Scripts\python.exe" -m bridge.mobile %scanx_route%
) else (
    where py >nul 2>nul
    if errorlevel 1 (python -m bridge.mobile %scanx_route%) else (py -3 -m bridge.mobile %scanx_route%)
)
pause
