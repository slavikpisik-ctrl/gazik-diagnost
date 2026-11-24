@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_shortcut.ps1"
timeout /t 4 >nul
