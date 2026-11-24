@echo off
chcp 65001 >nul
cd /d "%~dp0.."
echo Автодиаг для других ИИ по адресу http://127.0.0.1:8766/mcp
echo Профиль по умолчанию - только чтение. Всё: AUTODIAG_HTTP.bat --profile full
echo Закроешь окно - мост остановится. Адаптер за раз держит кто-то один.
set PYTHONUTF8=1
".venv\Scripts\python.exe" -m bridge.server --http --port 8766 %*
pause
