# Ярлык «Автодиаг» на рабочем столе: открывает окно программы (страница в браузере).
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pyw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pyw)) {
    Write-Host 'Нет окружения .venv: сначала запусти setup\SETUP.bat' -ForegroundColor Red
    exit 1
}
$desktop = [Environment]::GetFolderPath('Desktop')
$lnk = Join-Path $desktop 'Автодиаг.lnk'
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($lnk)
$s.TargetPath = $pyw
$s.Arguments = '-m bridge.gui'
$s.WorkingDirectory = $root
$s.IconLocation = (Join-Path $root 'setup\autodiag.ico') + ',0'
$s.Description = 'Автодиаг: диагностика автомобиля'
$s.Save()
Write-Host "Ярлык готов: $lnk" -ForegroundColor Green
